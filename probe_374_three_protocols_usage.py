#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""渠道 374 (Moonshot_kimi-k3.1-pro 原厂直连) 三大协议 usage 与报文格式全量抓包探针。

覆盖：
  A. OpenAI Chat Completions  POST /v1/chat/completions   非流式 + 流式
  B. Anthropic Messages        POST /v1/messages          非流式 + 流式
  C. OpenAI Responses          POST /v1/responses         非流式 + 流式

特性：
  * 凭据仅从环境变量读取（User 作用域兜底 winreg），输出全程脱敏；
  * 保留完整响应头、完整 body、完整原始 SSE 行（含每行到达时刻）；
  * 全量落盘为 channel_374_kimi_k3.1_pro_three_protocols_raw.json。

用法：
  python probe_374_three_protocols_usage.py [--url https://pinducloud.com.cn] [--channel 374]
"""

import argparse
import json
import os
import sys
import time
import urllib.error
import urllib.request

MODEL = "kimi-k3.1-pro"
PROMPT = "1+1=? 用一句话回答。"
OUT_FILE = "channel_374_kimi_k3.1_pro_three_protocols_raw.json"


# --------------------------------------------------------------------------- #
# 凭据
# --------------------------------------------------------------------------- #
def getenv(name):
    v = os.getenv(name)
    if v:
        return v.strip()
    if sys.platform == "win32":
        try:
            import winreg
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Environment") as k:
                val, _ = winreg.QueryValueEx(k, name)
                return (val or "").strip()
        except Exception:
            return ""
    return ""


def get_pinned_key(channel_id):
    key = getenv("NEWAPI_ADMIN_KEY") or getenv("NEWAPI_ADMIN_TOKEN") or getenv("NEWAPI_KEY") or getenv("API_KEY")
    if not key:
        raise ValueError("无法获取管理员基础 Key，请检查 NEWAPI_ADMIN_KEY。")
    parts = key.split("-")
    base = "-".join(parts[:-1]) if len(parts) > 1 and parts[-1].isdigit() else key
    return "{}-{}".format(base, channel_id)


def mask_key(k):
    if not k:
        return "***"
    return k[:3] + "***" + k[-4:] if len(k) > 8 else "***"


# --------------------------------------------------------------------------- #
# HTTP
# --------------------------------------------------------------------------- #
def _hdr_dict(resp):
    out = {}
    for k, v in resp.headers.items():
        out[k.lower()] = v
    return out


def call_nonstream(url, payload, api_key, timeout=120):
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        url, data=data,
        headers={"Authorization": "Bearer " + api_key, "Content-Type": "application/json",
                 "Accept": "application/json", "User-Agent": "dsh-probe/374"},
        method="POST")
    rec = {"url": url, "request_body": payload, "mode": "non-stream"}
    t0 = time.time()
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", "replace")
            rec["status_code"] = resp.status
            rec["headers"] = _hdr_dict(resp)
            rec["duration_sec"] = round(time.time() - t0, 3)
            rec["raw_body_text"] = raw
            try:
                rec["body"] = json.loads(raw)
            except Exception:
                rec["body"] = None
                rec["body_parse_error"] = True
            return rec
    except urllib.error.HTTPError as e:
        body = e.read().decode("utf-8", "replace")
        rec["status_code"] = e.code
        rec["headers"] = _hdr_dict(e)
        rec["duration_sec"] = round(time.time() - t0, 3)
        rec["raw_body_text"] = body
        try:
            rec["body"] = json.loads(body)
        except Exception:
            rec["body"] = None
        return rec
    except Exception as e:
        rec["status_code"] = None
        rec["error"] = "%s: %s" % (type(e).__name__, e)
        rec["duration_sec"] = round(time.time() - t0, 3)
        return rec


def call_stream(url, payload, api_key, timeout=180):
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        url, data=data,
        headers={"Authorization": "Bearer " + api_key, "Content-Type": "application/json",
                 "Accept": "text/event-stream", "Cache-Control": "no-cache", "User-Agent": "dsh-probe/374"},
        method="POST")
    rec = {"url": url, "request_body": payload, "mode": "stream"}
    t0 = time.time()
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            rec["status_code"] = resp.status
            rec["headers"] = _hdr_dict(resp)
            raw_lines = []
            ttft = None
            for raw in resp:
                line = raw.decode("utf-8", "replace").rstrip("\r\n")
                if ttft is None and line.strip():
                    ttft = round(time.time() - t0, 3)
                raw_lines.append({"t": round(time.time() - t0, 3), "line": line})
            rec["duration_sec"] = round(time.time() - t0, 3)
            rec["ttft_sec"] = ttft
            rec["raw_sse_lines"] = raw_lines
            rec["raw_sse_text"] = "\n".join(x["line"] for x in raw_lines)
            return rec
    except urllib.error.HTTPError as e:
        body = e.read().decode("utf-8", "replace")
        rec["status_code"] = e.code
        rec["headers"] = _hdr_dict(e)
        rec["duration_sec"] = round(time.time() - t0, 3)
        rec["raw_sse_text"] = body
        rec["error_body"] = body
        return rec
    except Exception as e:
        rec["status_code"] = None
        rec["error"] = "%s: %s" % (type(e).__name__, e)
        rec["duration_sec"] = round(time.time() - t0, 3)
        return rec


# --------------------------------------------------------------------------- #
# 结构提取
# --------------------------------------------------------------------------- #
def structure_summary(rec):
    """从非流式 body 提取字段结构摘要（不裁剪字段名）。"""
    body = rec.get("body")
    if not isinstance(body, dict):
        return {"note": "no JSON body"}
    s = {"top_level_keys": list(body.keys())}
    s["usage_keys"] = list(body.get("usage", {}).keys()) if isinstance(body.get("usage"), dict) else None
    s["usage"] = body.get("usage")
    if "choices" in body and body["choices"]:
        msg = body["choices"][0].get("message", {})
        s["choices0_keys"] = list(body["choices"][0].keys())
        s["choices0_message_keys"] = list(msg.keys())
        s["finish_reason"] = body["choices"][0].get("finish_reason")
    if "content" in body and isinstance(body["content"], list):
        s["content_block_types"] = [b.get("type") for b in body["content"]]
        s["content0_keys"] = list(body["content"][0].keys()) if body["content"] else []
    if "stop_reason" in body:
        s["stop_reason"] = body.get("stop_reason")
    if "output" in body and isinstance(body["output"], list):
        s["output_types"] = [o.get("type") for o in body["output"]]
        s["output0_keys"] = list(body["output"][0].keys()) if body["output"] else []
        for o in body["output"]:
            if o.get("type") == "message" and o.get("content"):
                s["output_message_content0_keys"] = list(o["content"][0].keys())
                break
    return s


def stream_summary(rec):
    lines = rec.get("raw_sse_lines") or []
    events, datas = [], []
    for x in lines:
        l = x["line"]
        if l.startswith("event:"):
            events.append(l[6:].strip())
        elif l.startswith("data:"):
            d = l[5:].strip()
            datas.append(d)
    return {
        "line_count": len(lines),
        "event_types": sorted(set(events)),
        "event_count": len(events),
        "data_count": len(datas),
        "has_done_sentinel": "[DONE]" in datas,
    }


# --------------------------------------------------------------------------- #
# main
# --------------------------------------------------------------------------- #
def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--url", default="https://pinducloud.com.cn")
    ap.add_argument("--channel", type=int, default=374)
    args = ap.parse_args()

    base = args.url.rstrip("/")
    api_key = get_pinned_key(args.channel)
    out = {
        "channel_id": args.channel,
        "channel_name": "Moonshot_kimi-k3.1-pro",
        "model": MODEL,
        "gateway": base,
        "pinned_key_masked": mask_key(api_key),
        "prompt": PROMPT,
        "captured_at_epoch": int(time.time()),
        "captured_at_local": time.strftime("%Y-%m-%d %H:%M:%S"),
        "requests": {},
    }
    print("=== 渠道 %s 三大协议 usage 全量抓包 | 网关 %s | 凭据 %s ===" % (args.channel, base, mask_key(api_key)))

    plan = [
        ("chat_nonstream", "/v1/chat/completions",
         {"model": MODEL, "messages": [{"role": "user", "content": PROMPT}], "stream": False}, call_nonstream),
        ("chat_stream", "/v1/chat/completions",
         {"model": MODEL, "messages": [{"role": "user", "content": PROMPT}], "stream": True}, call_stream),
        ("anthropic_nonstream", "/v1/messages",
         {"model": MODEL, "messages": [{"role": "user", "content": PROMPT}], "max_tokens": 128, "stream": False}, call_nonstream),
        ("anthropic_stream", "/v1/messages",
         {"model": MODEL, "messages": [{"role": "user", "content": PROMPT}], "max_tokens": 128, "stream": True}, call_stream),
        ("responses_nonstream", "/v1/responses",
         {"model": MODEL, "input": PROMPT, "stream": False}, call_nonstream),
        ("responses_stream", "/v1/responses",
         {"model": MODEL, "input": PROMPT, "stream": True}, call_stream),
    ]

    idx = 0
    for name, path, payload, fn in plan:
        idx += 1
        print("\n[%d/6] %s -> POST %s" % (idx, name, path))
        rec = fn(base + path, payload, api_key)
        rec["name"] = name
        if fn is call_stream:
            rec["summary"] = stream_summary(rec)
        else:
            rec["summary"] = structure_summary(rec)
        out["requests"][name] = rec
        print("    status=%s duration=%ss ttft=%s" % (rec.get("status_code"), rec.get("duration_sec"), rec.get("ttft_sec")))
        print("    summary=%s" % json.dumps(rec["summary"], ensure_ascii=False)[:400])

    with open(OUT_FILE, "w", encoding="utf-8") as f:
        json.dump(out, f, ensure_ascii=False, indent=2)
    print("\n[OK] 原始报文已落盘: %s" % os.path.abspath(OUT_FILE))


if __name__ == "__main__":
    main()
