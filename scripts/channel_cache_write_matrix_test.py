# -*- coding: utf-8 -*-
"""
多渠道路由 · kimi-k3.1-pro 缓存写入功能字段生效矩阵测试
渠道: 391, 361, 412, 418, 420, 417, 372, 376
协议: /v1/messages (Anthropic) · /v1/responses (OpenAI Responses) · /v1/chat/completions (OpenAI Chat)
模式: 非流式 / 流式
场景: 每个 (协议 x 模式) 冷启动 1 轮 + 热启动 1 轮
采集: 完整响应头 + 完整 usage（含 cache_creation / cache_read / cached_tokens 等缓存字段）
"""
import os
import sys
import json
import time
import random
import urllib.request
import urllib.error
import winreg
import concurrent.futures as cf
from datetime import datetime

GATEWAY = "https://pinducloud.com.cn"
MODEL = "kimi-k3.1-pro"
CHANNELS = ["391", "361", "412", "418", "420", "417", "372", "376"]

# 关注的关键响应头（缓存写入相关）
KEY_HEADER_HINTS = ("msh-", "cache", "ratelimit", "request-id", "x-request", "trace",
                    "content-type", "transfer-encoding", "content-encoding")


def get_admin_key():
    k = os.environ.get("NEWAPI_ADMIN_KEY") or os.environ.get("NEWAPI_ADMIN_TOKEN")
    if k:
        return k
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Environment") as reg:
            for name in ["NEWAPI_ADMIN_KEY", "NEWAPI_ADMIN_TOKEN", "NEWAPI_KEY", "API_KEY"]:
                try:
                    val, _ = winreg.QueryValueEx(reg, name)
                    if val:
                        return val
                except FileNotFoundError:
                    pass
    except Exception:
        pass
    return None


def build_pinned_key(raw_key, channel_id):
    if not raw_key:
        raise ValueError("No Admin Key found")
    base = raw_key
    if base.startswith("sk-"):
        parts = base.split("-")
        if len(parts) >= 3 and parts[-1].isdigit():
            base = "-".join(parts[:-1])
    return f"{base}-{channel_id}"


def make_prompt(proto, nonce):
    prefix = f"Benchmark test nonce {nonce}. Respond with 1. "
    needed = 1884 if proto in ("messages", "responses") else 1952
    return prefix + ("hello " * needed)


def build_request(proto, stream, prompt, key):
    headers = {"Content-Type": "application/json"}
    if proto == "messages":
        url = f"{GATEWAY}/v1/messages"
        headers["x-api-key"] = key
        headers["anthropic-version"] = "2023-06-01"
        payload = {
            "model": MODEL,
            "messages": [{
                "role": "user",
                "content": [{
                    "type": "text",
                    "text": prompt,
                }],
            }],
            # 顶层缓存开关（166 实测与块级等效，统一放顶层）
            "cache_control": {"type": "ephemeral"},
            "max_tokens": 1,
            "thinking": {"type": "disabled"},
            "stream": stream,
        }
    elif proto == "responses":
        url = f"{GATEWAY}/v1/responses"
        headers["Authorization"] = f"Bearer {key}"
        payload = {
            "model": MODEL,
            "input": prompt,
            "max_output_tokens": 1,
            "thinking": {"type": "disabled"},
            "stream": stream,
        }
    else:
        url = f"{GATEWAY}/v1/chat/completions"
        headers["Authorization"] = f"Bearer {key}"
        payload = {
            "model": MODEL,
            "messages": [{"role": "user", "content": prompt}],
            "max_tokens": 1,
            "stream": stream,
        }
    return url, headers, payload


def do_request(proto, stream, prompt, key):
    url, headers, payload = build_request(proto, stream, prompt, key)
    req = urllib.request.Request(url, headers=headers,
                                 data=json.dumps(payload).encode("utf-8"))
    t0 = time.time()
    out = {
        "protocol": proto,
        "stream": stream,
        "elapsed_ms": None,
        "ttft_ms": None,
        "status_code": None,
        "resp_headers": {},
        "key_headers": {},
        "raw_response": "",
        "parsed_response": None,
        "error": None,
    }
    try:
        with urllib.request.urlopen(req, timeout=180) as resp:
            out["status_code"] = resp.status
            hdrs = [(k, v) for k, v in resp.headers.items()]
            out["resp_headers"] = {k: v for k, v in hdrs}
            out["key_headers"] = {
                k: v for k, v in hdrs
                if any(h in k.lower() for h in KEY_HEADER_HINTS)
            }
            if not stream:
                raw = resp.read()
                out["elapsed_ms"] = round((time.time() - t0) * 1000, 2)
                out["ttft_ms"] = out["elapsed_ms"]
                text = raw.decode("utf-8", errors="replace")
                out["raw_response"] = text
                try:
                    out["parsed_response"] = json.loads(text)
                except Exception:
                    pass
            else:
                lines = []
                first = None
                for line in resp:
                    if first is None:
                        first = time.time()
                    lines.append(line.decode("utf-8", errors="replace"))
                out["elapsed_ms"] = round((time.time() - t0) * 1000, 2)
                out["ttft_ms"] = round((first - t0) * 1000, 2) if first else None
                out["raw_response"] = "".join(lines)
    except urllib.error.HTTPError as e:
        out["elapsed_ms"] = round((time.time() - t0) * 1000, 2)
        out["status_code"] = e.code
        try:
            out["resp_headers"] = {k: v for k, v in e.headers.items()}
            out["key_headers"] = {
                k: v for k, v in e.headers.items()
                if any(h in k.lower() for h in KEY_HEADER_HINTS)
            }
        except Exception:
            pass
        out["raw_response"] = e.read().decode("utf-8", errors="replace")
        out["error"] = f"HTTPError {e.code}"
    except Exception as e:
        out["elapsed_ms"] = round((time.time() - t0) * 1000, 2)
        out["error"] = f"{type(e).__name__}: {e}"
    return out


def parse_sse_events(raw):
    events = []
    cur = None
    for line in raw.split("\n"):
        s = line.strip()
        if not s:
            continue
        if s.startswith("event:"):
            cur = s[6:].strip()
        elif s.startswith("data:"):
            events.append({"event": cur, "data": s[5:].strip()})
    return events


def extract_usage(proto, stream, res):
    """返回 (usage_raw, usage_source)"""
    if not stream:
        p = res.get("parsed_response") or {}
        if isinstance(p, dict) and "usage" in p:
            return p["usage"], "body.usage"
        return {}, "none"
    events = parse_sse_events(res.get("raw_response", ""))
    if proto == "messages":
        merged = {}
        for ev in events:
            try:
                d = json.loads(ev["data"])
            except Exception:
                continue
            if ev["event"] == "message_start" and isinstance(d.get("message"), dict):
                merged.update(d["message"].get("usage") or {})
            elif ev["event"] == "message_delta" and d.get("usage"):
                merged.update(d["usage"])
        return merged, "sse.message_start+message_delta"
    if proto == "responses":
        for ev in reversed(events):
            try:
                d = json.loads(ev["data"])
            except Exception:
                continue
            r = d.get("response") if isinstance(d.get("response"), dict) else None
            if r and r.get("usage"):
                return r["usage"], f"sse.{ev['event'] or 'response'}"
            if d.get("usage"):
                return d["usage"], f"sse.{ev['event'] or 'chunk'}"
        return {}, "none"
    # chat
    for ev in reversed(events):
        try:
            d = json.loads(ev["data"])
        except Exception:
            continue
        if d.get("usage"):
            return d["usage"], "sse.chunk.usage"
    return {}, "none"


def extract_cache_view(proto, usage):
    """从各协议 usage 中提炼缓存三态：write / read / 命中率"""
    v = {
        "cache_creation_tokens": 0,
        "cache_read_tokens": 0,
        "cached_tokens": 0,
        "prompt_tokens": 0,
        "output_tokens": 0,
        "write_5m": 0,
        "write_1h": 0,
    }
    if not usage:
        return v
    if proto == "messages":
        v["cache_creation_tokens"] = usage.get("cache_creation_input_tokens", 0) or 0
        v["cache_read_tokens"] = usage.get("cache_read_input_tokens", 0) or 0
        v["write_5m"] = usage.get("claude_cache_creation_5_m_tokens", 0) or 0
        v["write_1h"] = usage.get("claude_cache_creation_1_h_tokens", 0) or 0
        v["prompt_tokens"] = (usage.get("input_tokens", 0) or 0) + v["cache_read_tokens"]
        v["output_tokens"] = usage.get("output_tokens", 0) or 0
        v["cached_tokens"] = v["cache_read_tokens"]
    else:
        v["prompt_tokens"] = usage.get("input_tokens", usage.get("prompt_tokens", 0)) or 0
        v["output_tokens"] = usage.get("output_tokens", usage.get("completion_tokens", 0)) or 0
        details = usage.get("input_tokens_details") or usage.get("prompt_tokens_details") or {}
        v["cached_tokens"] = (details.get("cached_tokens", 0) or 0)
        v["cache_read_tokens"] = v["cached_tokens"]
        # 写入量：Chat 投在 prompt_tokens_details.cache_write_tokens，
        #        Responses 投在**顶层** usage.cache_write_tokens（不在 details 内）
        write = (details.get("cache_write_tokens", 0) or 0)
        write = write or (usage.get("cache_write_tokens", 0) or 0)
        # 兼容把 Anthropic 风格字段平铺或嵌在 details 内的网关
        write = write or (usage.get("cache_creation_input_tokens", 0) or 0)
        write = write or (details.get("cache_creation_input_tokens", 0) or 0)
        v["cache_creation_tokens"] = write
        cre = details.get("cache_creation") or usage.get("cache_creation") or {}
        v["write_5m"] = (cre.get("ephemeral_5m_input_tokens", 0) or 0) or \
                        (usage.get("claude_cache_creation_5_m_tokens", 0) or 0)
        v["write_1h"] = (cre.get("ephemeral_1h_input_tokens", 0) or 0) or \
                        (usage.get("claude_cache_creation_1_h_tokens", 0) or 0)
    if v["prompt_tokens"]:
        v["hit_rate"] = round(v["cached_tokens"] / v["prompt_tokens"] * 100, 2)
    else:
        v["hit_rate"] = None
    return v


def extract_msh_headers(key_headers):
    return {k: v for k, v in key_headers.items() if "msh-" in k.lower()}


def run_scenario(channel, proto, stream, key):
    nonce = f"{channel}-{proto}-{'S' if stream else 'N'}-{random.randint(10**8, 10**9)}"
    prompt = make_prompt(proto, nonce)
    rounds = []
    for state in ("cold", "warm"):
        res = do_request(proto, stream, prompt, key)
        usage, src = extract_usage(proto, stream, res)
        view = extract_cache_view(proto, usage)
        rounds.append({
            "state": state,
            "status_code": res["status_code"],
            "elapsed_ms": res["elapsed_ms"],
            "ttft_ms": res["ttft_ms"],
            "error": res["error"],
            "usage_raw": usage,
            "usage_source": src,
            "cache_view": view,
            "msh_headers": extract_msh_headers(res["key_headers"]),
            "key_headers": res["key_headers"],
            "resp_headers": res["resp_headers"],
            "raw_response": res["raw_response"],
        })
    return {
        "channel": channel,
        "protocol": proto,
        "stream": stream,
        "nonce": nonce,
        "rounds": rounds,
    }


def main():
    raw = get_admin_key()
    tasks = []
    for ch in CHANNELS:
        for proto in ("messages", "responses", "chat"):
            for stream in (False, True):
                tasks.append((ch, proto, stream))

    results = []
    key_cache = {ch: build_pinned_key(raw, ch) for ch in CHANNELS}
    started = datetime.now().isoformat(timespec="seconds")
    print(f"[{started}] 共 {len(tasks)} 个场景（{len(CHANNELS)} 渠道 x 3 协议 x 2 模式），并发执行...")

    def worker(t):
        ch, proto, stream = t
        try:
            return run_scenario(ch, proto, stream, key_cache[ch])
        except Exception as e:
            return {"channel": ch, "protocol": proto, "stream": stream,
                    "fatal": f"{type(e).__name__}: {e}", "rounds": []}

    with cf.ThreadPoolExecutor(max_workers=len(tasks)) as ex:
        futs = {ex.submit(worker, t): t for t in tasks}
        for f in cf.as_completed(futs):
            r = f.result()
            results.append(r)
            tag = f"{r['channel']}/{r['protocol']}/{'S' if r['stream'] else 'N'}"
            ok = [x["status_code"] for x in r.get("rounds", [])]
            print(f"  done {tag} -> {ok}")

    results.sort(key=lambda x: (CHANNELS.index(x["channel"]),
                                ["messages", "responses", "chat"].index(x["protocol"]),
                                x["stream"]))
    payload = {
        "meta": {
            "gateway": GATEWAY,
            "model": MODEL,
            "channels": CHANNELS,
            "started_at": started,
            "finished_at": datetime.now().isoformat(timespec="seconds"),
            "scenario_count": len(tasks),
        },
        "results": results,
    }
    os.makedirs("reports", exist_ok=True)
    path = "reports/channel_kimi_k31_pro_cache_write_matrix.json"
    with open(path, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, indent=2)
    print(f"\n结果已写入 {path}")
    return path


if __name__ == "__main__":
    PINNED_KEY = None
    main()
