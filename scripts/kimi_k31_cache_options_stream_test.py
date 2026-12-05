# -*- coding: utf-8 -*-
"""
kimi-k3.1-pro 三渠道（432 / 421 / 424）缓存缺陷专项测试

覆盖缺陷方提出的三个问题：
  Q1  非法 prompt_cache_options.mode（如 readonly）未被 400 拒绝
      （只对 chat / responses 判定；messages 协议没有这个字段，见 MODE_SKIP）
  Q2  带 stream 的请求不触发缓存写入，响应体中无 cache_write_tokens
  Q3  删除 stream / stream_options.include_usage=false 后缓存才正常

设计要点：
  * 每个「协议 x 流式配置」做 1 冷 + 1 热，热启动 read 是否命中，
    是「到底有没有写缓存」的独立证据（不依赖 usage 是否回传）
  * S_FALSE 臂（include_usage=false）额外追加一次**非流式同 prompt 复核**，
    用于区分「真的没写缓存」与「usage 未回传（客户端表象）」
  * 每轮都抓完整响应头，单独抽取 Msh-Usage-Cache-Write-Tokens-5m / -1h
  * max_tokens / max_output_tokens 统一 32（=1 会让 Messages 流式丢 message_delta）

用法:
  python scripts/kimi_k31_cache_options_stream_test.py --channels 432 421 424
"""
import argparse
import concurrent.futures as cf
import json
import os
import random
import ssl
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime

GATEWAY = "https://pinducloud.com.cn"
MODEL = "kimi-k3.1-pro"
MAX_OUT = 32
TIMEOUT = 180

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "scripts"))

KEY_HEADER_HINTS = ("msh-", "cache", "ratelimit", "request-id", "x-request",
                    "trace", "content-type", "transfer-encoding", "content-encoding",
                    "x-new-api", "x-upstream")

ARMS = [
    ("N", False, None),
    ("S_TRUE", True, {"include_usage": True}),
    ("S_FALSE", True, {"include_usage": False}),
    ("S_NONE", True, "none"),
]
PROTOS = ("messages", "responses", "chat")
MODE_CASES = [
    ("implicit", 200),      # 合法枚举，期望放行
    ("readonly", 400),      # 截图实测：期望 400，实际 200 → 缺陷
    ("bogus_mode", 400),    # 非法枚举对照组
]

# prompt_cache_options 是 OpenAI 侧（chat / responses）的请求字段；Anthropic Messages
# 表达缓存档位只用 cache_control.ttl，协议里没有这个键（网关 Claude DTO 里也没有），
# 网关静默忽略非本协议字段是正确行为。因此在 messages 上「非法 mode 应 400」不成立，
# 只保留 implicit 放行这一条断言，避免把正确行为记成缺陷。
MODE_SKIP = {"messages": ("readonly", "bogus_mode")}


# ---------------------------------------------------------------- 凭据与路由
def get_relay_key():
    """测试用 Key：优先 NEWAPI_ADMIN_KEY / PINDU_CN_TOKEN，均支持 sk-xxx-<channel> 钉住。"""
    try:
        import site_creds
        k = site_creds.resolve("cn", "token")
        if k:
            return k
    except Exception:
        pass
    import winreg
    for name in ("NEWAPI_ADMIN_KEY", "PINDU_CN_TOKEN", "NEWAPI_KEY"):
        if os.environ.get(name):
            return os.environ[name]
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Environment") as reg:
            for name in ("NEWAPI_ADMIN_KEY", "PINDU_CN_TOKEN"):
                try:
                    v, _ = winreg.QueryValueEx(reg, name)
                    if v:
                        return v
                except FileNotFoundError:
                    pass
    except Exception:
        pass
    raise RuntimeError("未找到 relay Key（NEWAPI_ADMIN_KEY / PINDU_CN_TOKEN）")


def pinned_key(raw, channel):
    base = raw.strip()
    parts = base.split("-")
    if len(parts) >= 3 and parts[-1].isdigit():
        base = "-".join(parts[:-1])
    return f"{base}-{channel}"


# ---------------------------------------------------------------- 请求构造
def make_prompt(proto, nonce):
    prefix = f"Benchmark test nonce {nonce}. Respond with 1. "
    needed = 1884 if proto in ("messages", "responses") else 1952
    return prefix + ("hello " * needed)


def build(proto, prompt, stream, stream_options, cache_options=None):
    h = {"Content-Type": "application/json"}
    if proto == "messages":
        url = f"{GATEWAY}/v1/messages"
        h["x-api-key"] = KEY_PLACEHOLDER
        h["anthropic-version"] = "2023-06-01"
        payload = {
            "model": MODEL,
            "messages": [{"role": "user", "content": [
                {"type": "text", "text": prompt,
                 "cache_control": {"type": "ephemeral"}}]}],
            "max_tokens": MAX_OUT,
            "thinking": {"type": "disabled"},
            "stream": stream,
        }
    elif proto == "responses":
        url = f"{GATEWAY}/v1/responses"
        h["Authorization"] = "Bearer " + KEY_PLACEHOLDER
        payload = {
            "model": MODEL,
            "input": prompt,
            "max_output_tokens": MAX_OUT,
            "thinking": {"type": "disabled"},
            "stream": stream,
        }
    else:
        url = f"{GATEWAY}/v1/chat/completions"
        h["Authorization"] = "Bearer " + KEY_PLACEHOLDER
        payload = {
            "model": MODEL,
            "messages": [{"role": "user", "content": prompt}],
            "max_tokens": MAX_OUT,
            "stream": stream,
            "reasoning_effort": "low",
        }
    if stream and stream_options != "none" and stream_options is not None and proto == "chat":
        payload["stream_options"] = stream_options
    if cache_options is not None:
        payload["prompt_cache_options"] = cache_options
    return url, h, payload


KEY_PLACEHOLDER = "__KEY__"


def send(proto, prompt, stream, key, stream_options=None, cache_options=None, tries=4):
    url, headers, payload = build(proto, prompt, stream, stream_options, cache_options)
    for k in list(headers):
        headers[k] = headers[k].replace(KEY_PLACEHOLDER, key)
    body = json.dumps(payload).encode("utf-8")
    out = {"protocol": proto, "stream": stream, "request_body": payload,
           "status_code": None, "resp_headers": {}, "key_headers": {},
           "raw_response": "", "parsed": None, "error": None,
           "elapsed_ms": None, "ttft_ms": None, "attempts": 0}
    last_err = None
    for i in range(tries):
        out["attempts"] = i + 1
        req = urllib.request.Request(url, headers=headers, data=body)
        t0 = time.time()
        try:
            with urllib.request.urlopen(req, timeout=TIMEOUT) as resp:
                out["status_code"] = resp.status
                hdrs = list(resp.headers.items())
                out["resp_headers"] = dict(hdrs)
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
                out["resp_headers"] = dict(hdrs)
                out["key_headers"] = {k: v for k, v in hdrs
                                      if any(x in k.lower() for x in KEY_HEADER_HINTS)}
            except Exception:
                pass
            out["raw_response"] = e.read().decode("utf-8", errors="replace")
            out["error"] = f"HTTPError {e.code}"
            out["elapsed_ms"] = round((time.time() - t0) * 1000, 2)
            if e.code in (404, 429, 500, 502, 503, 504) and i < tries - 1:
                last_err = out["error"]
                time.sleep(min(1.5 * (i + 1), 6))
                continue
            return out
        except Exception as e:
            out["error"] = f"{type(e).__name__}: {e}"
            out["elapsed_ms"] = round((time.time() - t0) * 1000, 2)
            last_err = out["error"]
            if i < tries - 1:
                time.sleep(min(1.5 * (i + 1), 6))
                continue
            return out
    if last_err:
        out["error"] = last_err
    return out


# ---------------------------------------------------------------- 解析
def sse_events(raw):
    evs, cur = [], None
    for line in raw.split("\n"):
        s = line.strip()
        if not s:
            continue
        if s.startswith("event:"):
            cur = s[6:].strip()
        elif s.startswith("data:"):
            d = s[5:].strip()
            if d and d != "[DONE]":
                evs.append((cur, d))
    return evs


def usage_of(proto, stream, res):
    """返回 (usage_raw, usage_source, usage_chunk_seen)"""
    if not stream:
        p = res.get("parsed") or {}
        if isinstance(p, dict) and isinstance(p.get("usage"), dict):
            return p["usage"], "body.usage", True
        return {}, "none", False
    evs = sse_events(res.get("raw_response") or "")
    if proto == "messages":
        merged, src = {}, None
        for ev, data in evs:
            try:
                d = json.loads(data)
            except Exception:
                continue
            if ev == "message_start" and isinstance(d.get("message"), dict):
                u = d["message"].get("usage") or {}
                if u:
                    merged.update(u)
                    src = "sse.message_start"
            elif ev == "message_delta" and isinstance(d.get("usage"), dict):
                merged.update(d["usage"])
                src = (src + "+message_delta") if src else "sse.message_delta"
        return merged, (src or "none"), bool(merged)
    if proto == "responses":
        for ev, data in reversed(evs):
            try:
                d = json.loads(data)
            except Exception:
                continue
            r = d.get("response") if isinstance(d.get("response"), dict) else None
            if r and isinstance(r.get("usage"), dict):
                return r["usage"], f"sse.{ev or 'chunk'}.response.usage", True
            if isinstance(d.get("usage"), dict):
                return d["usage"], f"sse.{ev or 'chunk'}.usage", True
        return {}, "none", False
    for ev, data in reversed(evs):
        try:
            d = json.loads(data)
        except Exception:
            continue
        if isinstance(d.get("usage"), dict) and d["usage"]:
            return d["usage"], f"sse.{ev or 'chunk'}.usage", True
    return {}, "none", False


def cache_view(proto, usage):
    v = {"write": 0, "read": 0, "prompt": 0, "output": 0,
         "write_5m": 0, "write_1h": 0, "hit_rate": None}
    if not usage:
        return v
    if proto == "messages":
        v["write"] = usage.get("cache_creation_input_tokens", 0) or 0
        v["read"] = usage.get("cache_read_input_tokens", 0) or 0
        v["write_5m"] = usage.get("claude_cache_creation_5_m_tokens", 0) or 0
        v["write_1h"] = usage.get("claude_cache_creation_1_h_tokens", 0) or 0
        v["prompt"] = (usage.get("input_tokens", 0) or 0) + v["read"]
        v["output"] = usage.get("output_tokens", 0) or 0
    else:
        v["prompt"] = usage.get("input_tokens", usage.get("prompt_tokens", 0)) or 0
        v["output"] = usage.get("output_tokens", usage.get("completion_tokens", 0)) or 0
        det = usage.get("input_tokens_details") or usage.get("prompt_tokens_details") or {}
        v["read"] = det.get("cached_tokens", 0) or 0
        w = det.get("cache_write_tokens", 0) or 0
        w = w or (usage.get("cache_write_tokens", 0) or 0)
        w = w or (usage.get("cache_creation_input_tokens", 0) or 0)
        w = w or (det.get("cache_creation_input_tokens", 0) or 0)
        v["write"] = w
        cre = det.get("cache_creation") or usage.get("cache_creation") or {}
        v["write_5m"] = cre.get("ephemeral_5m_input_tokens", 0) or 0
        v["write_1h"] = cre.get("ephemeral_1h_input_tokens", 0) or 0
    if v["prompt"]:
        v["hit_rate"] = round(v["read"] / v["prompt"] * 100, 2)
    return v


def msh_headers(key_headers):
    return {k: v for k, v in key_headers.items() if "msh-" in k.lower()}


def round_record(state, res):
    usage, src, seen = usage_of(res["protocol"], res["stream"], res)
    v = cache_view(res["protocol"], usage)
    return {
        "state": state,
        "status_code": res["status_code"],
        "error": res["error"],
        "elapsed_ms": res["elapsed_ms"],
        "ttft_ms": res["ttft_ms"],
        "usage_source": src,
        "usage_chunk_seen": seen,
        "usage_raw": usage,
        "cache_view": v,
        "msh_headers": msh_headers(res["key_headers"]),
        "key_headers": res["key_headers"],
        "request_body": res["request_body"],
        "raw_response": (res["raw_response"] or "")[:12000],
        "raw_length": len(res["raw_response"] or ""),
    }


# ---------------------------------------------------------------- 任务
def task_mode(channel, key, proto, mode, expect):
    """Q1：非法 prompt_cache_options.mode 是否被 400 拒绝"""
    nonce = f"{channel}-MODE-{proto}-{mode}-{random.randint(10**8, 10**9)}"
    prompt = f"Say ok. nonce {nonce}."
    res = send(proto, prompt, False, key,
               cache_options={"mode": mode, "ttl": "5m"})
    got = res["status_code"]
    body = (res["raw_response"] or "")[:2000]
    return {
        "kind": "mode",
        "channel": channel,
        "protocol": proto,
        "mode": mode,
        "expected_status": expect,
        "actual_status": got,
        "pass": got == expect,
        "error_body": body if got != 200 else "",
        "request_body": res["request_body"],
        "raw_response": body,
        "elapsed_ms": res["elapsed_ms"],
        "error": res["error"],
    }


def task_arm(channel, key, proto, arm, stream, stream_options):
    """Q2 / Q3：流式配置 x 缓存写入与 usage 回传"""
    nonce = f"{channel}-{proto}-{arm}-{random.randint(10**8, 10**9)}"
    prompt = make_prompt(proto, nonce)
    rounds = []
    cold = send(proto, prompt, stream, key, stream_options=stream_options)
    rounds.append(round_record("cold", cold))
    warm = send(proto, prompt, stream, key, stream_options=stream_options)
    rounds.append(round_record("warm", warm))
    # S_FALSE 臂追加非流式复核：证明缓存到底有没有写
    extra = None
    if arm == "S_FALSE":
        verify = send(proto, prompt, False, key)
        extra = round_record("verify_nonstream", verify)
    return {
        "kind": "arm",
        "channel": channel,
        "protocol": proto,
        "arm": arm,
        "stream": stream,
        "stream_options": stream_options,
        "nonce": nonce,
        "cold": rounds[0],
        "warm": rounds[1],
        "verify_nonstream": extra,
    }


# ---------------------------------------------------------------- 判定
def judge_arm(r):
    cold_v = r["cold"]["cache_view"]
    warm_v = r["warm"]["cache_view"]
    ver = r["verify_nonstream"]["cache_view"] if r.get("verify_nonstream") else None
    cold_write = cold_v["write"]
    warm_read = warm_v["read"]
    ver_read = ver["read"] if ver else None
    ver_write = ver["write"] if ver else None
    usage_seen_cold = r["cold"]["usage_chunk_seen"]
    usage_seen_warm = r["warm"]["usage_chunk_seen"]
    # 缓存是否真的写入：冷启动报写入量，或热启动/复核读命中
    really_written = (cold_write > 0) or (warm_read > 0) or (ver_read or 0) > 0
    # 是否回传了写入量
    reported = (cold_write > 0) or (ver_write or 0) > 0

    so = r.get("stream_options")
    so = so if isinstance(so, dict) else {}
    if r["stream"] and so.get("include_usage") is False:
        # include_usage=false：usage 块本就不下发，属协议预期
        if not usage_seen_cold and not usage_seen_warm:
            if really_written:
                verdict = "表象：usage 未下发（include_usage=false），缓存实际已写入"
                level = "info"
            else:
                verdict = "缓存未写入，且 usage 未下发，无法区分 → 需看非流式复核"
                level = "warn"
        else:
            verdict = "include_usage=false 却仍收到 usage 块"
            level = "warn"
    else:
        if not usage_seen_cold:
            verdict = "冷启动未收到任何 usage 块"
            level = "fail"
        elif cold_write == 0:
            if really_written:
                verdict = "cache_write_tokens 缺失，但热启动读命中 → 仅写入量未上报"
                level = "fail"
            else:
                verdict = "冷启动 write=0 且热启动 read=0 → 缓存完全未生效"
                level = "fail"
        else:
            verdict = "缓存写入正常上报"
            level = "pass"

    return {
        "verdict": verdict,
        "level": level,
        "cold_write": cold_write,
        "warm_read": warm_read,
        "warm_hit_rate": warm_v["hit_rate"],
        "verify_read": ver_read,
        "really_written": really_written,
        "reported": reported,
        "usage_seen_cold": usage_seen_cold,
        "usage_seen_warm": usage_seen_warm,
    }


# ---------------------------------------------------------------- 主流程
def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--channels", nargs="+", default=["432", "421", "424"])
    ap.add_argument("--out", default=None)
    ap.add_argument("--workers", type=int, default=12)
    args = ap.parse_args()

    raw = get_relay_key()
    keys = {c: pinned_key(raw, c) for c in args.channels}
    started = datetime.now().isoformat(timespec="seconds")
    print(f"[{started}] 渠道={args.channels} 模型={MODEL} 并发={args.workers}")

    mode_tasks, arm_tasks = [], []
    skipped = []
    for ch in args.channels:
        for proto in PROTOS:
            for mode, expect in MODE_CASES:
                if mode in MODE_SKIP.get(proto, ()):
                    skipped.append(f"{ch}/{proto}/{mode}")
                    continue
                mode_tasks.append((ch, proto, mode, expect))
            for arm, stream, so in ARMS:
                arm_tasks.append((ch, proto, arm, stream, so))

    if skipped:
        print("跳过（非本协议字段，不判 400）：" + ", ".join(skipped))

    total = len(mode_tasks) + len(arm_tasks)
    print(f"共 {total} 个任务（Q1 {len(mode_tasks)} + Q2/Q3 {len(arm_tasks)}）")

    mode_res, arm_res = [], []
    done = [0]

    def work_mode(t):
        ch, proto, mode, expect = t
        try:
            r = task_mode(ch, keys[ch], proto, mode, expect)
        except Exception as e:
            r = {"kind": "mode", "channel": ch, "protocol": proto, "mode": mode,
                 "fatal": f"{type(e).__name__}: {e}"}
        done[0] += 1
        print(f"  [{done[0]}/{total}] MODE {ch}/{proto}/{mode} -> {r.get('actual_status')} "
              f"({'PASS' if r.get('pass') else 'FAIL'})")
        return r

    def work_arm(t):
        ch, proto, arm, stream, so = t
        try:
            r = task_arm(ch, keys[ch], proto, arm, stream, so)
            r["judge"] = judge_arm(r)
        except Exception as e:
            r = {"kind": "arm", "channel": ch, "protocol": proto, "arm": arm,
                 "fatal": f"{type(e).__name__}: {e}"}
        done[0] += 1
        j = r.get("judge") or {}
        print(f"  [{done[0]}/{total}] ARM {ch}/{proto}/{arm} "
              f"cold_w={j.get('cold_write')} warm_r={j.get('warm_read')} {j.get('level')}")
        return r

    with cf.ThreadPoolExecutor(max_workers=args.workers) as ex:
        futs = [ex.submit(work_mode, t) for t in mode_tasks]
        futs += [ex.submit(work_arm, t) for t in arm_tasks]
        for f in cf.as_completed(futs):
            r = f.result()
            (mode_res if r.get("kind") == "mode" else arm_res).append(r)

    mode_res.sort(key=lambda x: (args.channels.index(x["channel"]),
                                 PROTOS.index(x["protocol"]),
                                 [m for m, _ in MODE_CASES].index(x.get("mode", ""))))
    arm_res.sort(key=lambda x: (args.channels.index(x["channel"]),
                                PROTOS.index(x["protocol"]),
                                [a[0] for a in ARMS].index(x.get("arm", ""))))

    payload = {
        "meta": {
            "gateway": GATEWAY,
            "model": MODEL,
            "channels": args.channels,
            "started_at": started,
            "finished_at": datetime.now().isoformat(timespec="seconds"),
            "max_output_tokens": MAX_OUT,
            "arms": [a[0] for a in ARMS],
            "mode_cases": [m for m, _ in MODE_CASES],
            "mode_skipped": skipped,
            "mode_skip_reason": ("prompt_cache_options 非 Anthropic Messages 协议字段，"
                                 "该协议用 cache_control 表达档位；静默忽略是正确行为"),
        },
        "q1_mode_validation": mode_res,
        "q2_q3_stream_cache": arm_res,
    }
    os.makedirs(os.path.join(ROOT, "reports"), exist_ok=True)
    out = args.out or os.path.join(ROOT, "reports",
                                   "_kimi_k31_cache_options_stream_" +
                                   "_".join(args.channels) + ".json")
    with open(out, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, indent=2)
    print(f"\n原始数据 -> {out}")
    return out


if __name__ == "__main__":
    main()
