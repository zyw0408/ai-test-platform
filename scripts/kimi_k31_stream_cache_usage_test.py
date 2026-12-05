# -*- coding: utf-8 -*-
"""kimi-k3.1-pro 缓存写入字段复现脚本（按缺陷单原始请求体纠正版）

纠正点（相对 scripts/kimi_k31_cache_options_stream_test.py）：
  1. 请求体结构与缺陷单一致：Chat 协议，长文本放在 **system 角色**，
     user 消息只放一句短问，而不是把长文本塞进 user 消息。
  2. max_tokens 用缺陷单里的 max_completion_tokens=4096。
  3. prompt_cache_options 固定为 {"mode": "implicit", "ttl": "5m"}（合法枚举）。
  4. 核心对比就是截图断言：stream_options.include_usage=false → 响应里应无缓存写入字段；
     include_usage=true → 应有。据此设 4 臂。

臂（Arm）：
  S_FALSE  stream=true  + stream_options={"include_usage": false}   ← 缺陷单原始报文
  S_TRUE   stream=true  + stream_options={"include_usage": true}
  STRIP    stream=true  + stream_options 缺省（踏岚所说「删掉这两个参数」）
  N        非流式（stream 与 stream_options 均缺省）

每臂跑冷启动 + 同前缀热请求；usage 缺失的臂额外追加一次非流式复核，
用于区分「缓存没写」与「usage 没回传」。

用法：
  python scripts/kimi_k31_stream_cache_usage_test.py --channels 424 432 --workers 8
输出：
  reports/_kimi_k31_stream_cache_usage_<channels>.json
"""
import argparse
import json
import os
import random
import sys
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
try:
    import site_creds
except Exception:
    site_creds = None

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
GATEWAY = "https://pinducloud.com.cn"
MODEL = "kimi-k3.1-pro"
MAX_COMPLETION_TOKENS = 4096
TIMEOUT = 300
KEY_HEADER_HINTS = ("msh-", "x-oneapi-request-id", "x-upstream-request-id",
                    "x-request-id", "x-new-api-version")

# 缺陷单原始 system 文本（完整保留，缓存前缀需 ≥1024 token 才会建立）
SYS_TEXT = (
    "Reading edition: caaak8l\n\nTHE SEA AND THE ART OF NAVIGATION\n\n"
    "The sea has always been a mirror in which people see both their smallness and their ambition. "
    "Long before charts and compasses, sailors read the water the way farmers read the sky, gathering "
    "meaning from the color of a wave, the temperature of a current, the flight of a distant bird. To go "
    "to sea was to accept uncertainty as a companion and to trust that patient observation, gathered over "
    "many voyages, could be shaped into something like knowledge. That slow accumulation of practical "
    "wisdom is the true origin of navigation, and it predates by centuries the instruments we now consider "
    "essential.\n\nEarly mariners hugged the coast because the coast was legible. A headland, a river mouth, "
    "a particular stand of trees on a ridge: these were landmarks that could be memorized and passed from "
    "one generation to the next. Coasting was safe in the sense that land was always near, but it was also "
    "slow, and it exposed ships to the very rocks and shoals that the shoreline concealed. The great leap in "
    "seafaring came when sailors learned to leave the land behind on purpose, to sail out of sight of "
    "anything fixed, and to find their way home again by reference to things that could not be touched.\n\n"
    "The sky offered the first reliable guide. The sun rose in a predictable arc, and its height at noon "
    "told an experienced observer roughly how far north or south the ship had wandered. At night the stars "
    "turned overhead in their ancient wheel, and among them the pole star held nearly still, a fixed lantern "
    "around which the whole heavens seemed to revolve. By measuring the angle between that star and the "
    "horizon, a navigator could estimate latitude with surprising accuracy, and this single measurement "
    "anchored countless voyages across otherwise featureless water.\n\nLongitude was a harder and crueler "
    "problem. Latitude could be read from the height of a star, but longitude depended on time, and time at "
    "sea was maddeningly difficult to keep. To know how far east or west a ship had traveled, a navigator "
    "needed to compare local noon, easily found by watching the sun, against the time at a known reference "
    "place far away. A clock that could hold that reference time through storms, damp, and the constant "
    "heaving of the deck would solve the puzzle, but for generations no such clock existed. Ships were "
    "lost, fleets ran aground, and fortunes sank because sailors could measure one dimension of their "
    "position and only guess at the other.\n\nIn the absence of reliable timekeeping, navigators leaned on "
    "a method called dead reckoning. Starting from a known position, they recorded the ship's heading from "
    "the compass and estimated its speed, often by throwing a knotted line over the stern and counting how "
    "quickly the knots ran out. Multiplying speed by time gave distance, and distance along a heading gave a "
    "new position, which became the starting point for the next calculation. It was ingenious, but it was "
    "also fragile: every small error in speed or heading compounded with the last, so that after many days "
    "the estimated position and the true position could drift far apart. A single unnoticed current could "
    "carry a ship silently off its supposed track.\n\nThe magnetic compass, when it arrived, transformed this "
    "fragile art. A sliver of magnetized iron, free to turn, would settle toward the north, and suddenly a "
    "navigator had a steady reference even under a sky smothered by cloud. Yet the compass brought its own "
    "subtleties. The magnetic pole does not sit exactly at the geographic pole, so the needle points a little "
    "off true north by an amount that changes from place to place. Iron in the ship itself could tug the "
    "needle astray. Careful navigators learned to correct for these errors, keeping tables and making test "
    "observations, turning a simple instrument into a precise one through discipline and attention.\n\n"
    "Charts grew alongside instruments, and the making of charts became a craft as demanding as sailing "
    "itself. A good chart compressed the accumulated experience of many voyages into a single sheet: the "
    "shape of a coastline, the depth of water sounded fathom by fathom, the position of a reef that had "
    "claimed a ship a decade earlier. Cartographers wrestled with the impossible task of drawing a round "
    "world on flat paper, and the compromises they chose shaped how sailors thought about distance and "
    "direction. One famous projection stretched the far north and south enormously, but it had a priceless "
    "virtue: a straight line drawn on it corresponded to a constant compass heading, so a navigator could "
    "rule a line from port to port and simply steer along it.\n\nThe instruments of angle measurement "
    "matured in parallel. Simple devices for sighting a star gave way to more refined ones, and eventually "
    "to the sextant, an elegant tool that used mirrors to bring the image of a star down to the horizon so "
    "the angle between them could be read against a finely divided arc. Because the sextant measured the "
    "angle between two objects rather than relying on a fixed frame, it worked even on a rolling deck, and "
    "in skilled hands it delivered readings accurate to a fraction of a degree. With a good sextant, clear "
    "tables of the positions of the sun and stars, and eventually a dependable clock, the two great "
    "questions of latitude and longitude could both be answered."
)

USER_TEXT = "请用一句话概括你的角色。"
SYS_SUFFIX = "\n\n请翻译后一句话概括下"

ARMS = [
    # name,        stream, stream_options
    ("S_FALSE", True, {"include_usage": False}),
    ("S_TRUE", True, {"include_usage": True}),
    ("STRIP", True, "none"),
    ("N", False, None),
]
ARM_CN = {
    "S_FALSE": "stream=true + include_usage=false（缺陷单原始报文）",
    "S_TRUE": "stream=true + include_usage=true",
    "STRIP": "stream=true + stream_options 缺省（删掉这两个参数）",
    "N": "非流式（stream 与 stream_options 均缺省）",
}


# ------------------------------------------------------------------ 凭据
def get_relay_key():
    if site_creds:
        try:
            k = site_creds.resolve("cn", "token")
            if k:
                return k.strip()
        except Exception:
            pass
    for name in ("PINDU_CN_TOKEN", "NEWAPI_ADMIN_KEY", "NEWAPI_ADMIN_ACCESS_TOKEN"):
        v = os.environ.get(name)
        if v:
            return v.strip()
    try:
        import winreg
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, "Environment") as k:
            for name in ("PINDU_CN_TOKEN", "NEWAPI_ADMIN_KEY", "NEWAPI_ADMIN_ACCESS_TOKEN"):
                try:
                    v, _ = winreg.QueryValueEx(k, name)
                    if v:
                        return v.strip()
                except OSError:
                    continue
    except Exception:
        pass
    raise SystemExit("未找到可用凭据（PINDU_CN_TOKEN / NEWAPI_ADMIN_KEY）")


def pinned_key(raw, channel):
    base = raw
    for pre in ("sk-",):
        if base.startswith(pre):
            base = base[len(pre):]
    return "sk-%s-%s" % (base, channel)


# ------------------------------------------------------------------ 请求
def build(stream, stream_options, nonce):
    """按缺陷单结构构造请求体：长文本在 system，短问在 user。

    关键：nonce 必须放在 system 内容的**最前面**。
    若放在末尾，各臂/各次重复之间会共享那段完全相同的长前缀，
    「冷启动」请求就会直接命中别的臂刚写入的缓存（表现为 cold 就有 cached_tokens），
    冷/热对比随之失效。缺陷单原文本身没有 nonce，这里只前置一行读取编号，
    既隔离前缀，又保持 system 承载长文的原始形态。
    """
    sys_content = "Reading edition: %s\n\n" % nonce + SYS_TEXT + SYS_SUFFIX
    payload = {
        "max_completion_tokens": MAX_COMPLETION_TOKENS,
        "messages": [
            {"content": sys_content, "role": "system"},
            {"content": USER_TEXT, "role": "user"},
        ],
        "model": MODEL,
        "prompt_cache_options": {"mode": "implicit", "ttl": "5m"},
        "reasoning_effort": "low",
    }
    if stream:
        payload["stream"] = True
        if stream_options != "none" and stream_options is not None:
            payload["stream_options"] = stream_options
    return payload


def send(stream, stream_options, key, nonce, tries=4):
    payload = build(stream, stream_options, nonce)
    url = GATEWAY + "/v1/chat/completions"
    headers = {"Content-Type": "application/json",
               "Authorization": "Bearer " + key,
               "User-Agent": "dsh-kimi-cache-probe"}
    body = json.dumps(payload).encode("utf-8")
    out = {"status_code": None, "key_headers": {}, "raw_response": "",
           "parsed": None, "error": None, "elapsed_ms": None,
           "ttft_ms": None, "attempts": 0, "request_body": payload}
    last_err = None
    for i in range(tries):
        out["attempts"] = i + 1
        req = urllib.request.Request(url, headers=headers, data=body)
        t0 = time.time()
        try:
            with urllib.request.urlopen(req, timeout=TIMEOUT) as resp:
                out["status_code"] = resp.status
                hdrs = list(resp.headers.items())
                out["key_headers"] = {k: v for k, v in hdrs
                                      if any(x in k.lower() for x in KEY_HEADER_HINTS)}
                if not stream:
                    raw = resp.read()
                    out["elapsed_ms"] = round((time.time() - t0) * 1000, 2)
                    out["ttft_ms"] = out["elapsed_ms"]
                    txt = raw.decode("utf-8", errors="replace")
                    out["raw_response"] = txt
                    try:
                        out["parsed"] = json.loads(txt)
                    except Exception:
                        pass
                else:
                    chunks, first = [], None
                    for line in resp:
                        if first is None:
                            first = time.time()
                        chunks.append(line.decode("utf-8", errors="replace"))
                    out["elapsed_ms"] = round((time.time() - t0) * 1000, 2)
                    out["ttft_ms"] = round((first - t0) * 1000, 2) if first else None
                    out["raw_response"] = "".join(chunks)
            return out
        except urllib.error.HTTPError as e:
            out["status_code"] = e.code
            try:
                hdrs = list(e.headers.items())
                out["key_headers"] = {k: v for k, v in hdrs
                                      if any(x in k.lower() for x in KEY_HEADER_HINTS)}
            except Exception:
                pass
            out["raw_response"] = e.read().decode("utf-8", errors="replace")
            out["error"] = "HTTPError %s" % e.code
            out["elapsed_ms"] = round((time.time() - t0) * 1000, 2)
            if e.code in (404, 429, 500, 502, 503, 504) and i < tries - 1:
                last_err = out["error"]
                time.sleep(min(1.5 * (i + 1), 6))
                continue
            return out
        except Exception as e:
            out["error"] = "%s: %s" % (type(e).__name__, e)
            out["elapsed_ms"] = round((time.time() - t0) * 1000, 2)
            last_err = out["error"]
            if i < tries - 1:
                time.sleep(min(1.5 * (i + 1), 6))
                continue
            return out
    if last_err:
        out["error"] = last_err
    return out


# ------------------------------------------------------------------ 解析
def sse_events(raw):
    evs, cur = [], None
    for line in (raw or "").split("\n"):
        s = line.strip()
        if not s:
            continue
        if s.startswith("event:"):
            cur = s[6:].strip()
        elif s.startswith("data:"):
            d = s[5:].strip()
            if d and d != "[DONE]":
                try:
                    evs.append((cur, json.loads(d)))
                except Exception:
                    pass
    return evs


def usage_of(stream, res):
    """返回 (usage_raw, usage_source, usage_seen)"""
    if not stream:
        p = res.get("parsed") or {}
        if isinstance(p, dict) and isinstance(p.get("usage"), dict):
            return p["usage"], "body.usage", True
        return {}, "none", False
    for ev, d in reversed(sse_events(res.get("raw_response"))):
        if isinstance(d.get("usage"), dict) and d["usage"]:
            return d["usage"], "sse.%s.usage" % (ev or "chunk"), True
    return {}, "none", False


def cache_view(usage):
    v = {"write": 0, "read": 0, "prompt": 0, "output": 0, "write_5m": 0}
    if not usage:
        return v
    v["prompt"] = usage.get("prompt_tokens") or usage.get("input_tokens") or 0
    v["output"] = usage.get("completion_tokens") or usage.get("output_tokens") or 0
    det = usage.get("prompt_tokens_details") or usage.get("input_tokens_details") or {}
    v["read"] = det.get("cached_tokens") or 0
    w = det.get("cache_write_tokens") or usage.get("cache_write_tokens") or 0
    w = w or det.get("cache_creation_input_tokens") or usage.get("cache_creation_input_tokens") or 0
    v["write"] = w or 0
    cre = det.get("cache_creation") or usage.get("cache_creation") or {}
    v["write_5m"] = cre.get("ephemeral_5m_input_tokens") or 0
    if v["prompt"]:
        v["hit_rate"] = round(v["read"] / float(v["prompt"]) * 100, 2)
    else:
        v["hit_rate"] = None
    return v


def has_write_field(usage):
    """usage 中是否**存在**缓存写入字段（哪怕值为 0）——截图的断言就是「有没有这个字段」。"""
    if not usage:
        return False
    det = usage.get("prompt_tokens_details") or usage.get("input_tokens_details") or {}
    return any(k in det for k in ("cache_write_tokens", "cache_creation", "cache_creation_input_tokens")) \
        or ("cache_write_tokens" in usage) or ("cache_creation_input_tokens" in usage)


def round_record(state, res):
    usage, src, seen = usage_of(res.get("_stream"), res)
    v = cache_view(usage)
    return {
        "state": state,
        "status_code": res["status_code"],
        "error": res["error"],
        "elapsed_ms": res["elapsed_ms"],
        "ttft_ms": res["ttft_ms"],
        "usage_source": src,
        "usage_seen": seen,
        "usage_raw": usage,
        "has_write_field": has_write_field(usage),
        "cache_view": v,
        "msh_headers": {k: v2 for k, v2 in res["key_headers"].items() if "msh-" in k.lower()},
        "key_headers": res["key_headers"],
        "raw_response": (res["raw_response"] or "")[:12000],
        "raw_length": len(res["raw_response"] or ""),
    }


def msh(kh):
    return {k: v for k, v in (kh or {}).items() if "msh-" in k.lower()}


# ------------------------------------------------------------------ 用例
def task_arm(channel, key, arm, stream, stream_options, idx):
    nonce = "k31c%02d%04d" % (idx, random.randint(1000, 9999))
    rounds = []
    r1 = send(stream, stream_options, key, nonce)
    r1["_stream"] = stream
    rounds.append(round_record("cold", r1))
    r2 = send(stream, stream_options, key, nonce)
    r2["_stream"] = stream
    rounds.append(round_record("warm", r2))

    extra = None
    # usage 缺失的臂：非流式复核，证明缓存到底写没写
    if rounds[0]["usage_source"] == "none":
        r3 = send(False, None, key, nonce)
        r3["_stream"] = False
        extra = round_record("verify_nonstream", r3)
    return {
        "kind": "arm", "channel": channel, "arm": arm,
        "arm_desc": ARM_CN.get(arm, arm),
        "stream": stream,
        "stream_options": None if stream_options == "none" else stream_options,
        "nonce": nonce,
        "cold": rounds[0], "warm": rounds[1],
        "verify_nonstream": extra,
    }


def judge(r):
    """核心断言（来自缺陷单截图）：
       include_usage=false → 响应里没有缓存写入字段；include_usage=true → 有。
       同时判断缓存本身是否真的写入（用非流式复核兜底）。
       注意：has_field 只看本次流式响应（cold/warm），非流式复核单独看，不能混算。"""
    if r.get("status_code_blocked"):
        return dict(level="blocked", verdict="渠道不可用，未取得有效响应")
    c, w = r["cold"], r["warm"]
    ver = r.get("verify_nonstream")
    cv, wv = c["cache_view"], w["cache_view"]
    ver_cv = (ver or {}).get("cache_view") or {}
    ver_read = ver_cv.get("read", 0) or 0
    stream_has_field = bool(c["has_write_field"] or w["has_write_field"])
    stream_has_usage = c["usage_source"] != "none" or w["usage_source"] != "none"
    really_written = cv["write"] > 0 or wv["read"] > 0 or ver_read > 0

    if r["arm"] == "S_FALSE":
        if not stream_has_usage and really_written:
            return dict(level="expect",
                        verdict="符合缺陷单陈述：关闭 usage 后响应里无 usage/缓存写入字段；"
                                "非流式复核热读 %s，缓存实际已写入" % ver_read)
        if not stream_has_field and really_written:
            return dict(level="expect",
                        verdict="符合缺陷单陈述：关闭 usage 后无缓存写入字段（缓存实际已写入）")
        if stream_has_field:
            return dict(level="info", verdict="关闭 usage 仍返回了缓存写入字段（与缺陷单陈述不符）")
        return dict(level="bad", verdict="关闭 usage 且非流式复核也未命中，需人工复核")
    if r["arm"] == "S_TRUE":
        if cv["write"] > 0:
            return dict(level="ok", verdict="开启 usage 有缓存写入字段，冷写 %s" % cv["write"])
        if stream_has_field:
            return dict(level="warn", verdict="有写入字段但值为 0")
        return dict(level="bad", verdict="开启 usage 却无缓存写入字段（缓存已写，热读 %s）" % (wv["read"] or ver_read))
    if not stream_has_field and really_written:
        return dict(level="bad", verdict="无写入字段（热读 %s 证明缓存已写）" % (wv["read"] or ver_read))
    if cv["write"] > 0 and wv["read"] > 0:
        return dict(level="ok", verdict="正常：冷写 %s → 热读 %s" % (cv["write"], wv["read"]))
    if cv["write"] > 0 and wv["read"] == 0:
        return dict(level="warn", verdict="冷写 %s 但热读 0" % cv["write"])
    return dict(level="warn", verdict="冷写 %s / 热读 %s" % (cv["write"], wv["read"]))


def run_channel(channel, key, workers, idx_base, repeat=1):
    pk = pinned_key(key, channel)
    tasks = [(arm, stream, so, rep) for rep in range(repeat) for arm, stream, so in ARMS]
    results = []
    with ThreadPoolExecutor(max_workers=workers) as ex:
        futs = {ex.submit(task_arm, channel, pk, arm, stream, so, idx_base + i): (arm, rep)
                for i, (arm, stream, so, rep) in enumerate(tasks)}
        for f in as_completed(futs):
            arm, rep = futs[f]
            try:
                rec = f.result()
                rec["repeat"] = rep
                results.append(rec)
            except Exception as e:
                results.append({"kind": "arm", "channel": channel, "arm": arm, "repeat": rep,
                                "error": "%s: %s" % (type(e).__name__, e),
                                "status_code_blocked": False,
                                "cold": {"status_code": None, "usage_source": "none",
                                         "cache_view": cache_view({}), "has_write_field": False,
                                         "msh_headers": {}, "usage_raw": {}, "raw_response": ""},
                                "warm": {"status_code": None, "usage_source": "none",
                                         "cache_view": cache_view({}), "has_write_field": False,
                                         "msh_headers": {}, "usage_raw": {}, "raw_response": ""},
                                "verify_nonstream": None})
    order = {a[0]: i for i, a in enumerate(ARMS)}
    results.sort(key=lambda r: (r.get("repeat", 0), order.get(r.get("arm"), 9)))
    for r in results:
        blocked = False
        if r.get("cold", {}).get("status_code") == 403:
            body = (r["cold"].get("raw_response") or "") + ""
            blocked = "has been disabled" in body
        r["status_code_blocked"] = blocked
        r["judge"] = judge(r)
        print("  [%s] r%d %-8s cold_w=%-5s warm_r=%-5s field=%s msh=%s | %s" % (
            channel, r.get("repeat", 0) + 1, r["arm"],
            r["cold"]["cache_view"]["write"], r["warm"]["cache_view"]["read"],
            r["cold"]["has_write_field"], "有" if r["cold"]["msh_headers"] else "无",
            r["judge"]["verdict"][:52]))
        sys.stdout.flush()
    return results


def summarize(results):
    """按 渠道 × 臂 聚合多次重复，统计写入字段出现率，用于判定稳定性。"""
    agg = {}
    for r in results:
        k = (str(r["channel"]), r["arm"])
        a = agg.setdefault(k, {"n": 0, "field": 0, "write_ok": 0, "read_ok": 0,
                               "writes": [], "reads": [], "blocked": 0})
        a["n"] += 1
        if r.get("status_code_blocked"):
            a["blocked"] += 1
            continue
        c, w = r["cold"], r["warm"]
        if c["has_write_field"] or w["has_write_field"]:
            a["field"] += 1
        cw = c["cache_view"]["write"]
        wr = w["cache_view"]["read"]
        a["writes"].append(cw)
        a["reads"].append(wr)
        if cw > 0:
            a["write_ok"] += 1
        if wr > 0:
            a["read_ok"] += 1
    return agg


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--channels", nargs="+", default=["424", "432"])
    ap.add_argument("--workers", type=int, default=8)
    ap.add_argument("--repeat", type=int, default=3, help="每臂重复次数，用于统计字段上报稳定性")
    ap.add_argument("--out", default=None)
    args = ap.parse_args()

    raw = get_relay_key()
    chs = [str(c) for c in args.channels]
    started = datetime.now().isoformat(timespec="seconds")
    print("[%s] 复现脚本｜渠道=%s 模型=%s 并发=%d 每臂重复=%d" % (
        datetime.now().strftime("%Y-%m-%dT%H:%M:%S"), chs, MODEL, args.workers, args.repeat))
    print("请求体结构：Chat 协议 / 长文本在 system / max_completion_tokens=%d / "
          "prompt_cache_options={implicit,5m} / reasoning_effort=low" % MAX_COMPLETION_TOKENS)
    print("共 %d 个用例（%d 渠道 × %d 臂 × %d 次，每次冷+热%s）" % (
        len(chs) * len(ARMS) * args.repeat, len(chs), len(ARMS), args.repeat,
        "，usage 缺失另加非流式复核"))

    all_recs = []
    for i, ch in enumerate(chs):
        all_recs.extend(run_channel(ch, raw, args.workers, i * 200, args.repeat))

    agg = summarize(all_recs)
    print("\n汇总（写入字段出现率 / 冷写>0 / 热读>0）：")
    for (ch, arm) in sorted(agg, key=lambda k: (str(k[0]), [a[0] for a in ARMS].index(k[1]))):
        a = agg[(ch, arm)]
        if a["blocked"]:
            print("  [%s] %-8s 全部被拦截（渠道禁用）" % (ch, arm))
            continue
        n = a["n"] - a["blocked"]
        print("  [%s] %-8s n=%-2d 字段命中 %d/%d  冷写>0 %d/%d  热读>0 %d/%d  冷写样本=%s 热读样本=%s" % (
            ch, arm, n, a["field"], n, a["write_ok"], n, a["read_ok"], n,
            a["writes"], a["reads"]))

    out = args.out or os.path.join(
        ROOT, "reports", "_kimi_k31_stream_cache_usage_%s.json" % "_".join(chs))
    os.makedirs(os.path.dirname(out), exist_ok=True)
    with open(out, "w", encoding="utf-8") as f:
        json.dump({
            "meta": {"gateway": GATEWAY, "model": MODEL, "channels": chs,
                     "max_completion_tokens": MAX_COMPLETION_TOKENS,
                     "arms": [{"name": a, "stream": s, "stream_options": so} for a, s, so in ARMS],
                     "repeat": args.repeat,
                     "started_at": started,
                     "finished_at": datetime.now().isoformat(timespec="seconds"),
                     "sys_text_chars": len(SYS_TEXT), "user_text": USER_TEXT},
            "summary": {"%s|%s" % (k[0], k[1]): v for k, v in agg.items()},
            "records": all_recs,
        }, f, ensure_ascii=False, indent=2)
    print("\n原始数据 -> %s" % out)
    return out


if __name__ == "__main__":
    main()
