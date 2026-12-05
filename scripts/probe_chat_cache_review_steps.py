# -*- coding: utf-8 -*-
"""
复现并核验第三方 review `chat-cache-review.md` 对渠道 421 的三条缓存写入指控。

被核验的原始指控（chat-cache-review.md，2026-11-20 UTC+8，kimi-k3.1-pro，/chat/completions）：

  §1 响应缺 cached_tokens（5 次请求均 200，usage.prompt_tokens_details.cached_tokens 缺失）
     22.3 prompt_cache_options={"ttl":"","mode":"implicit"}      期望命中 0，实际 5m 写 1024
     22.4 {"ttl":"30m","mode":"implicit"}                        同上
     22.5 {"ttl":"5m","mode":null}                               同上
     22.6 {"ttl":null,"mode":"implicit"}                         同上
     23.8 {"mode":"explicit"}（同首写前缀，此前 implicit 1h 写 1152）期望命中 >800，实际「字段缺失 + 写 0」

  §2 短前缀写入
     22.7 prompt_cache_options={"ttl":"5m","mode":"implicit"}，
          system="Reading edition: fixed-boundary-7\\n\\n <22×sea>"、user="请只回答 OK。"，
          reasoning_effort=low、max_completion_tokens=1024
          期望「输入 <256 token ⇒ 写入 0」，实际 prompt_tokens=131、写 128

  §3 显式 5m 缓存过期与重写
     22.9 同 request body，首写 1152；两次响应头 Date 相隔 493 秒后再发，仍命中 1152、写入 0
          期望「等 >450 秒后 5m 缓存已过期 ⇒ 命中 0、重写 >800」

设计要点
--------
* 七步各用**互不相同**的随机前缀（22.7 逐字节复现 review 原文），并发发起，互不污染冷热判定。
* 22.9 冷写后阻塞等待 --wait-sec（默认 480 秒）再回读；它跑在自己的线程里，不拉长总时长。
* 判定只依赖两件事实：usage 字段**是否存在**、其值为多少；响应头 Msh-Usage-Cache-Write-Tokens-5m/-1h
  作为写入档位与写入量的独立证据（chat 协议 usage 侧本来就没有档位字段）。
* 落盘完整响应体 + 全部响应头，便于事后逐字复核。

用法
----
    python scripts/probe_chat_cache_review_steps.py --self-test
    python scripts/probe_chat_cache_review_steps.py --channels 421
    python scripts/probe_chat_cache_review_steps.py --channels 421 --wait-sec 480 --out reports/_pindu_cache_review_probe_421.json
"""
import argparse
import json
import os
import ssl
import sys
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from email.utils import parsedate_to_datetime

GATEWAY = "https://pinducloud.com.cn"
MODEL = "kimi-k3.1-pro"
MAX_COMPLETION = 1024
TIMEOUT = 300

_HERE = os.path.dirname(os.path.abspath(__file__))
_PARENT = os.path.dirname(_HERE)
ROOT = os.environ.get("CACHE_WRITE_ROOT") or (
    _PARENT if os.path.isdir(os.path.join(_PARENT, "reports")) else _HERE)
sys.path.insert(0, _HERE)

try:
    import site_creds
except Exception:                                     # noqa: BLE001
    site_creds = None

# 22.7 的原始 system 文本（逐字节复现 review，22 个 sea）
SHORT_SYS = "Reading edition: fixed-boundary-7\n\n " + " ".join(["sea"] * 22)
SHORT_USER = "请只回答 OK。"
LONG_USER = "第一次请求：请用一句话概括你的角色。"

# 长前缀目标 token（review §3 实测 prompt_tokens=1185 / 缓存块 1152，这里按同量级生成）
LONG_PREFIX_TOKENS = 1185
# §1 的四步（review 未给请求体，用同量级长前缀，保证能写出 1024 块）
PARAM_PREFIX_TOKENS = 1400


# ---------------------------------------------------------------- 凭据与路由
def get_relay_key():
    """推理 SK：site_creds 优先，其次环境变量 / 注册表（与既有缓存脚本一致）。"""
    if site_creds is not None:
        try:
            k = site_creds.resolve("cn", "token")
            if k:
                return k
        except Exception:                             # noqa: BLE001
            pass
    for name in ("NEWAPI_ADMIN_KEY", "PINDU_CN_TOKEN", "NEWAPI_KEY"):
        if os.environ.get(name):
            return os.environ[name]
    try:
        import winreg
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Environment") as reg:
            for name in ("NEWAPI_ADMIN_KEY", "PINDU_CN_TOKEN"):
                try:
                    v, _ = winreg.QueryValueEx(reg, name)
                    if v:
                        return v
                except FileNotFoundError:
                    pass
    except Exception:                                 # noqa: BLE001
        pass
    raise RuntimeError("未找到推理 Key（NEWAPI_ADMIN_KEY / PINDU_CN_TOKEN）")


def pinned_key(raw, channel):
    """sk-xxx-<渠道号> 后缀定点路由。"""
    base = (raw or "").strip()
    parts = base.split("-")
    if len(parts) >= 3 and parts[-1].isdigit():
        base = "-".join(parts[:-1])
    return "%s-%s" % (base, channel)


def make_prefix(nonce, target_tokens):
    """随机前缀：优先复用 pindu_cache_write_test 的词池（同一套生成口径）。"""
    try:
        import pindu_cache_write_test as pcw
        return pcw.make_prefix(nonce, target_tokens=target_tokens)
    except Exception:                                 # noqa: BLE001
        pass
    words = ("harbor tide lantern current bearing chart compass horizon reef anchor "
             "voyage wind sail rope knot star latitude longitude meridian sextant "
             "clock error drift depth fathom shoal coast headland river ridge landmark").split()
    n = max(40, int(target_tokens / 1.6))
    body, out, i = [], [], 0
    while i < n:
        step = 40
        out.append(" ".join(words[(i + j) % len(words)] for j in range(step)))
        i += step
    body.append("Reading edition %s." % nonce)
    body.extend(out)
    return "\n\n".join(body)


# ---------------------------------------------------------------- 请求与取证
def chat_payload(sys_text, user_text, cache_opts):
    p = {
        "model": MODEL,
        "messages": [{"role": "system", "content": sys_text},
                     {"role": "user", "content": user_text}],
        "reasoning_effort": "low",
        "max_completion_tokens": MAX_COMPLETION,
        "stream": False,
    }
    if cache_opts is not None:
        p["prompt_cache_options"] = cache_opts
    return p


def post(url, payload, key):
    """单次 POST，保留完整响应体与响应头。"""
    headers = {"Content-Type": "application/json", "Authorization": "Bearer " + key}
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    out = {"status": None, "headers": {}, "raw": "", "parsed": None,
           "error": None, "elapsed_ms": None, "sent_at": datetime.now().isoformat(timespec="seconds")}
    req = urllib.request.Request(url, headers=headers, data=body)
    t0 = time.time()
    try:
        with urllib.request.urlopen(req, timeout=TIMEOUT) as resp:
            out["status"] = resp.status
            out["headers"] = dict(resp.headers.items())
            out["raw"] = resp.read().decode("utf-8", errors="replace")
    except urllib.error.HTTPError as e:
        out["status"] = e.code
        try:
            out["headers"] = dict(e.headers.items())
        except Exception:                             # noqa: BLE001
            pass
        try:
            out["raw"] = e.read().decode("utf-8", errors="replace")
        except Exception:                             # noqa: BLE001
            out["raw"] = ""
        out["error"] = "HTTPError %s" % e.code
    except Exception as e:                            # noqa: BLE001
        out["error"] = "%s: %s" % (type(e).__name__, e)
    out["elapsed_ms"] = round((time.time() - t0) * 1000, 1)
    try:
        out["parsed"] = json.loads(out["raw"])
    except Exception:                                 # noqa: BLE001
        out["parsed"] = None
    out["evidence"] = extract(out)
    return out


def _hdr(headers, name):
    for k, v in (headers or {}).items():
        if k.lower() == name.lower():
            return v
    return None


def extract(resp):
    """把「字段是否存在 / 值是多少」抽成可判定的证据块。"""
    parsed = resp.get("parsed") if isinstance(resp.get("parsed"), dict) else {}
    usage = parsed.get("usage") if isinstance(parsed.get("usage"), dict) else {}
    det = usage.get("prompt_tokens_details")
    det = det if isinstance(det, dict) else None
    keys = sorted(det.keys()) if det is not None else None
    h5 = _hdr(resp.get("headers"), "msh-usage-cache-write-tokens-5m")
    h1 = _hdr(resp.get("headers"), "msh-usage-cache-write-tokens-1h")
    return {
        "http": resp.get("status"),
        "request_id": _hdr(resp.get("headers"), "x-oneapi-request-id"),
        "date": _hdr(resp.get("headers"), "date"),
        "prompt_tokens": usage.get("prompt_tokens"),
        "completion_tokens": usage.get("completion_tokens"),
        "prompt_tokens_details_present": det is not None,
        "prompt_tokens_details_keys": keys,
        "cached_tokens_present": bool(det is not None and "cached_tokens" in det),
        "cached_tokens": (det or {}).get("cached_tokens"),
        "cache_write_tokens": (det or {}).get("cache_write_tokens"),
        "cache_creation": usage.get("cache_creation"),
        "hdr_write_5m": h5,
        "hdr_write_1h": h1,
        "error_body": (resp.get("parsed") or {}).get("error") if isinstance(resp.get("parsed"), dict) else None,
    }


def _int(v):
    try:
        return int(str(v).strip())
    except Exception:                                 # noqa: BLE001
        return None


def write_tokens(ev):
    """写入量：usage.cache_write_tokens 首选，缺失/为 0 时回落到响应头 5m+1h。"""
    w = _int(ev.get("cache_write_tokens"))
    if w:
        return w, "usage"
    h = (_int(ev.get("hdr_write_5m")) or 0) + (_int(ev.get("hdr_write_1h")) or 0)
    return h, "header"


def date_epoch(ev):
    d = ev.get("date")
    if not d:
        return None
    try:
        return parsedate_to_datetime(d).timestamp()
    except Exception:                                 # noqa: BLE001
        return None


# ---------------------------------------------------------------- 七个步骤
def step_param(out, name, opts, nonce, url, key, note):
    """22.3 / 22.4 / 22.5 / 22.6：参数放行 + 首次写入 + 字段回传。"""
    sys_text = make_prefix("rev-%s-%s" % (name, nonce), PARAM_PREFIX_TOKENS)
    payload = chat_payload(sys_text, LONG_USER, opts)
    r = post(url, payload, key)
    ev = r["evidence"]
    w, src = write_tokens(ev)
    verdict = "unknown"
    if ev["http"] == 200:
        if ev["cached_tokens_present"]:
            verdict = "not-reproduced(cached_tokens 存在)"
        else:
            verdict = "reproduced(cached_tokens 字段缺失)"
    elif ev["http"] == 400:
        verdict = "not-reproduced(网关 400 拒绝该参数)"
    out[name] = {
        "case": name, "desc": note, "opts": opts,
        "verdict": verdict,
        "write_tokens": w, "write_source": src,
        "evidence": ev,
        "sent_at": r["sent_at"], "raw_body": r["raw"][:4000],
    }


def step_22_7(out, nonce, url, key):
    """短前缀 131 token：期望「输入 <256 ⇒ 写入 0」。"""
    opts = {"ttl": "5m", "mode": "implicit"}
    sys_text = SHORT_SYS
    r = post(url, chat_payload(sys_text, SHORT_USER, opts), key)
    ev = r["evidence"]
    w, src = write_tokens(ev)
    prewarmed = bool(_int(ev.get("cached_tokens")) or 0)
    retried = None
    if prewarmed:
        # 原文本已被历史请求预热（命中 >0），加盐重取一次冷写数据，并保留首次结果
        salted = SHORT_SYS.replace("fixed-boundary-7", "fixed-boundary-7-%s" % nonce)
        r2 = post(url, chat_payload(salted, SHORT_USER, opts), key)
        retried = {"status": r2["status"], "evidence": r2["evidence"],
                   "raw_body": r2["raw"][:2000], "salted_system": salted}
        if r2["status"] == 200 and not (_int(r2["evidence"].get("cached_tokens")) or 0):
            r, ev = r2, r2["evidence"]
            w, src = write_tokens(ev)
    verdict = "unknown"
    if ev["http"] == 200:
        pt = _int(ev.get("prompt_tokens")) or 0
        verdict = ("reproduced(输入 %d <256 但写入 %d)" % (pt, w)) if w else \
                  "not-reproduced(输入 %d <256 写入 0)" % pt
    out["22.7"] = {
        "case": "22.7", "desc": "短前缀（131 token）写入断言：期望输入<256 时写入 0",
        "opts": opts, "system": SHORT_SYS, "user": SHORT_USER,
        "verdict": verdict, "write_tokens": w, "write_source": src,
        "evidence": ev, "raw_body": r["raw"][:4000],
        "prewarmed_retry": retried,
    }


def step_23_8(out, nonce, url, key):
    """explicit 回读：先 implicit+1h 写同前缀，再用 {"mode":"explicit"} 回读。"""
    sys_text = make_prefix("rev-23.8-%s" % nonce, LONG_PREFIX_TOKENS)
    w_opts = {"ttl": "1h", "mode": "implicit"}
    rw = post(url, chat_payload(sys_text, LONG_USER, w_opts), key)
    ev_w = rw["evidence"]
    w, src = write_tokens(ev_w)
    time.sleep(2)
    r_opts = {"mode": "explicit"}
    rr = post(url, chat_payload(sys_text, LONG_USER, r_opts), key)
    ev_r = rr["evidence"]
    hit = _int(ev_r.get("cached_tokens"))
    verdict = "unknown"
    if ev_r["http"] == 200:
        if not ev_r["cached_tokens_present"]:
            verdict = "reproduced(cached_tokens 字段缺失，无法回读命中量)"
        elif hit and hit > 800:
            verdict = "not-reproduced(命中 %d >800)" % hit
        else:
            verdict = "reproduced(命中 %s ≤800)" % hit
    elif ev_r["http"] == 400:
        verdict = "not-reproduced(网关 400 拒绝 explicit)"
    out["23.8"] = {
        "case": "23.8", "desc": "explicit 回读同前缀隐式缓存：期望命中 >800",
        "write_opts": w_opts, "read_opts": r_opts,
        "write_tokens": w, "write_source": src,
        "write_evidence": ev_w, "read_evidence": ev_r,
        "verdict": verdict, "raw_body": rr["raw"][:4000],
    }


def step_22_9(out, nonce, url, key, wait_sec):
    """5m 过期与重写：冷写 → 等 wait_sec → 同前缀重发。"""
    sys_text = make_prefix("rev-22.9-%s" % nonce, LONG_PREFIX_TOKENS)
    opts = {"ttl": "5m", "mode": "implicit"}
    payload = chat_payload(sys_text, LONG_USER, opts)
    r1 = post(url, payload, key)
    ev1 = r1["evidence"]
    w1, src1 = write_tokens(ev1)
    time.sleep(max(0, wait_sec))
    r2 = post(url, payload, key)
    ev2 = r2["evidence"]
    w2, src2 = write_tokens(ev2)
    hit2 = _int(ev2.get("cached_tokens"))
    d1, d2 = date_epoch(ev1), date_epoch(ev2)
    interval = round(d2 - d1, 1) if (d1 and d2) else None
    verdict = "unknown"
    if ev2["http"] == 200:
        if hit2:
            verdict = "reproduced(间隔 %s 秒仍命中 %d，写入 %d)" % (interval, hit2, w2)
        elif w2:
            verdict = "not-reproduced(间隔 %s 秒已重写 %d)" % (interval, w2)
        elif hit2 == 0 and w2 == 0:
            verdict = "not-reproduced(间隔 %s 秒命中 0、写入 0)" % interval
        else:
            verdict = "unknown(命中 %s、写入 %s)" % (hit2, w2)
    out["22.9"] = {
        "case": "22.9", "desc": "5m 缓存过期与重写：期望等 >450 秒后命中 0、重写 >800",
        "opts": opts, "wait_sec": wait_sec, "interval_sec": interval,
        "verdict": verdict,
        "write1": w1, "write1_source": src1, "write2": w2, "write2_source": src2,
        "evidence_cold": ev1, "evidence_recheck": ev2,
        "raw_body": r2["raw"][:4000],
    }


# ---------------------------------------------------------------- 自检
def self_test():
    ok = 0
    checks = []

    def chk(name, cond):
        nonlocal ok
        checks.append((name, bool(cond)))
        if cond:
            ok += 1

    chk("22.7 system 含 22 个 sea", SHORT_SYS.count("sea") == 22)
    chk("22.7 system 前缀正确", SHORT_SYS.startswith("Reading edition: fixed-boundary-7\n\n sea"))
    p = chat_payload("S", "U", {"ttl": "", "mode": "implicit"})
    chk("ttl 空串原样保留", p["prompt_cache_options"]["ttl"] == "")
    chk("ttl 空串 JSON 序列化保留", '"ttl": ""' in json.dumps(p, ensure_ascii=False))
    p2 = chat_payload("S", "U", {"ttl": "5m", "mode": None})
    chk("mode null 序列化为 null", '"mode": null' in json.dumps(p2, ensure_ascii=False))
    p3 = chat_payload("S", "U", {"ttl": None, "mode": "implicit"})
    chk("ttl null 序列化为 null", '"ttl": null' in json.dumps(p3, ensure_ascii=False))
    chk("model 字段正确", p3["model"] == MODEL)
    chk("reasoning_effort=low", p3["reasoning_effort"] == "low")
    chk("max_completion_tokens=1024", p3["max_completion_tokens"] == 1024)
    chk("非流式", p3["stream"] is False)

    ev_full = extract({"status": 200, "headers": {"X-Oneapi-Request-Id": "rid",
                                                  "Msh-Usage-Cache-Write-Tokens-5m": "128",
                                                  "Date": "Thu, 20 Nov 2026 06:21:02 GMT"},
                       "parsed": {"usage": {"prompt_tokens": 131,
                                            "prompt_tokens_details": {"cached_tokens": 0,
                                                                      "cache_write_tokens": 128}}}})
    chk("抽取 request_id（头名大小写无关）", ev_full["request_id"] == "rid")
    chk("抽取 hdr_write_5m", ev_full["hdr_write_5m"] == "128")
    chk("cached_tokens 存在且为 0", ev_full["cached_tokens_present"] and ev_full["cached_tokens"] == 0)
    ev_miss = extract({"status": 200, "headers": {},
                       "parsed": {"usage": {"prompt_tokens": 131,
                                            "prompt_tokens_details": {"cache_write_tokens": 128}}}})
    chk("cached_tokens 缺失被识别", ev_miss["cached_tokens_present"] is False)
    chk("details 键集合被记录", ev_miss["prompt_tokens_details_keys"] == ["cache_write_tokens"])
    ev_hdr_only = extract({"status": 200, "headers": {"Msh-Usage-Cache-Write-Tokens-5m": "128",
                                                      "Msh-Usage-Cache-Write-Tokens-1h": "0"},
                           "parsed": {"usage": {"prompt_tokens": 131,
                                                "prompt_tokens_details": {}}}})
    chk("写入量回落响应头", write_tokens(ev_hdr_only) == (128, "header"))
    ev_none = extract({"status": 200, "headers": {}, "parsed": {"usage": {"prompt_tokens": 131}}})
    chk("完全无写入证据时判 0", write_tokens(ev_none) == (0, "header"))
    chk("usage 有写入时优先 usage", write_tokens(ev_miss) == (128, "usage"))
    chk("写入量优先 usage", write_tokens(ev_full) == (128, "usage"))
    chk("400 响应不误判", extract({"status": 400, "headers": {}, "parsed": {"error": {"message": "x"}}})["http"] == 400)
    chk("前缀生成足够长", len(make_prefix("st-1", 400)) > 500)
    chk("pinned_key 加后缀", pinned_key("sk-abc", "421") == "sk-abc-421")
    chk("pinned_key 幂等", pinned_key("sk-abc-421", "421") == "sk-abc-421")

    for name, cond in checks:
        print("%s %s" % ("PASS" if cond else "FAIL", name))
    print("\n%d/%d 断言通过" % (ok, len(checks)))
    return 0 if ok == len(checks) else 1


# ---------------------------------------------------------------- 主流程
def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--channels", default="421")
    ap.add_argument("--model", default=None)
    ap.add_argument("--gateway", default=None)
    ap.add_argument("--wait-sec", type=float, default=480.0,
                    help="22.9 冷写后等待秒数（判别力需 >450，默认 480）")
    ap.add_argument("--out", default=None)
    ap.add_argument("--self-test", action="store_true")
    args = ap.parse_args()

    if args.self_test:
        return self_test()

    global GATEWAY, MODEL
    if args.gateway:
        GATEWAY = args.gateway[:-3] if args.gateway.endswith("/v1") else args.gateway
    if args.model:
        MODEL = args.model

    channels = [c.strip() for c in args.channels.split(",") if c.strip()]
    ch = channels[0]
    url = "%s/v1/chat/completions" % GATEWAY
    raw_key = get_relay_key()
    key = pinned_key(raw_key, ch)
    nonce = datetime.now().strftime("%m%d%H%M%S")

    started = datetime.now().isoformat(timespec="seconds")
    print("[%s] review 步骤复现 | 渠道=%s 模型=%s 等待=%ss 7 步并发"
          % (started, ch, MODEL, args.wait_sec))

    out = {}
    t0 = time.time()
    with ThreadPoolExecutor(max_workers=7) as ex:
        futs = {
            "22.3": ex.submit(step_param, out, "22.3", {"ttl": "", "mode": "implicit"},
                              nonce, url, key, "空 TTL：期望放行、命中 0"),
            "22.4": ex.submit(step_param, out, "22.4", {"ttl": "30m", "mode": "implicit"},
                              nonce, url, key, "TTL=30m（非 5m/1h 枚举）：期望放行或 400"),
            "22.5": ex.submit(step_param, out, "22.5", {"ttl": "5m", "mode": None},
                              nonce, url, key, "mode=null：期望 400 或放行"),
            "22.6": ex.submit(step_param, out, "22.6", {"ttl": None, "mode": "implicit"},
                              nonce, url, key, "ttl=null：期望 400 或放行"),
            "22.7": ex.submit(step_22_7, out, nonce, url, key),
            "23.8": ex.submit(step_23_8, out, nonce, url, key),
            "22.9": ex.submit(step_22_9, out, nonce, url, key, args.wait_sec),
        }
        for name, f in futs.items():
            try:
                f.result()
            except Exception as e:                     # noqa: BLE001
                out[name] = {"case": name, "error": "%s: %s" % (type(e).__name__, e)}
    elapsed = round(time.time() - t0, 1)

    report = {
        "meta": {
            "source_review": "chat-cache-review.md（第三方复核报告，2026-11-20 UTC+8）",
            "gateway": GATEWAY, "model": MODEL, "channel": ch,
            "started_at": started, "finished_at": datetime.now().isoformat(timespec="seconds"),
            "elapsed_sec": elapsed, "wait_sec": args.wait_sec,
            "steps": ["22.3", "22.4", "22.5", "22.6", "22.7", "23.8", "22.9"],
        },
        "steps": out,
    }
    out_path = args.out or os.path.join(ROOT, "reports", "_pindu_cache_review_probe_%s.json" % ch)
    os.makedirs(os.path.dirname(out_path), exist_ok=True)
    with open(out_path, "w", encoding="utf-8") as f:
        json.dump(report, f, ensure_ascii=False, indent=2)

    print("\n%s" % ("=" * 92))
    print("%-6s %-42s %-8s %-8s %s" % ("步骤", "判定", "HTTP", "写入", "命中/间隔"))
    print("-" * 92)
    for name in ("22.3", "22.4", "22.5", "22.6", "22.7", "23.8", "22.9"):
        s = out.get(name) or {}
        if "error" in s:
            print("%-6s ERROR %s" % (name, s["error"]))
            continue
        if name in ("23.8",):
            ev, w = s["read_evidence"], s["write_tokens"]
            extra = "命中=%s 写入=%s" % (ev.get("cached_tokens"), w)
        elif name == "22.9":
            ev, extra = s["evidence_recheck"], "间隔=%ss 命中=%s 写入=%s" % (
                s.get("interval_sec"), s["evidence_recheck"].get("cached_tokens"), s.get("write2"))
            w = s.get("write2")
        else:
            ev, w = s["evidence"], s.get("write_tokens")
            extra = "命中=%s" % ev.get("cached_tokens")
        print("%-6s %-42s %-8s %-8s %s" % (name, str(s.get("verdict"))[:42], ev.get("http"), w, extra))
    print("=" * 92)
    print("落盘：%s" % out_path)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
