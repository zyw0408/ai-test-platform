#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""宏欧 Kimi K3.1 Pro 接口反馈 —— 8 项缺陷复现与验收脚本（仅标准库）

来源：《宏欧 Kimi K3.1 Pro 接口测试反馈》第 1~8 节。每条用例都还原反馈单里的
原始请求体，并按反馈单写明的"预期行为"给出机器可判定结论，避免人工读报文。

用例映射（--items 选号）
  1  缓存读写用量       3 预热 + wait 3s + 5 重复 + 3 改尾 + 4 换前缀，每协议 15 次
  2  输出上限与用量      chat 32/128（普通+流式）、chat 16、messages 32/128、responses 32
  3  Responses 流式结构  response.completed / item:null / output:null / summary_index
  4  停止词              chat stop 字符串与数组、messages stop_sequences 与回显
  5  工具调用与回填      chat 动态工具 tool_choice=required、messages thinking 签名回传
  6  结构化输出          messages output_config.format、chat partial、chat logprobs
  7  视频与图片输入      video_url 抽帧读数、image_url 字符串形式（兼容性观察）
  8  非法参数校验        stream/temperature 类型错误、缺 messages、stream:"yes"

用法
  # 离线自检（不发任何请求，验证解析与判定逻辑）
  python scripts/probe_kimi_k31_pro_feedback.py --self-test

  # 预览将要发出的请求，不联网
  python scripts/probe_kimi_k31_pro_feedback.py --dry-run

  # 设置 Key（禁止写进命令行）
  set SUPPLIER_API_KEY=...            # Windows
  export SUPPLIER_API_KEY=...         # bash

  # 按渠道号占位路由（令牌取自 .secrets/sites.env 的 PINDU_CN_TOKEN，Key 不进命令行）
  python scripts/probe_kimi_k31_pro_feedback.py --pin-channel 467 \
      --url https://pinducloud.com.cn/v1 --model kimi-k3.1-pro

  # 全跑 8 项
  python scripts/probe_kimi_k31_pro_feedback.py

  # 只跑指定项（无需媒体素材的项）
  python scripts/probe_kimi_k31_pro_feedback.py --items 1,4,8

  # 带媒体素材跑第 7 项
  python scripts/probe_kimi_k31_pro_feedback.py --items 7 --media-dir inputs/media_k31pro

输出
  控制台逐条结论 + `reports/<YYYY-MM>/supplier_modelsai_kimi-k31pro_feedback.json`
  （含每个用例的请求体与响应证据，Authorization 不落盘）。退出码 0=无 FAIL。

边界
  · 第 7 项素材缺失时整项 SKIP，不伪造结论。
  · 第 5 项 messages 回填依赖首轮真实返回的 thinking 签名；首轮无签名则如实记为
    FAIL（这正是反馈单第 5 项的缺陷本身），不会拼接假签名。
  · 判定只针对反馈单声明的预期，不做额外基线、并发或稳定性扩项。
"""
import argparse
import base64
import json
import os
import re
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime
from pathlib import Path

try:  # Windows 控制台中文
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

DEFAULT_GATEWAY = "https://api.modelsai.cn/v1"
DEFAULT_MODEL = "xskj/kimi-k3.1-pro"
PROTO_PATHS = {"chat": "chat/completions", "responses": "responses", "messages": "messages"}
PROTO_CN = {"chat": "Chat", "responses": "Responses", "messages": "Messages"}
REQUEST_ID_HEADERS = (
    "x-oneapi-request-id", "x-request-id", "x-upstream-request-id",
    "x-new-api-request-id", "request-id", "x-amzn-requestid", "cf-ray",
)
KEY_ENV = ("SUPPLIER_API_KEY", "MODELSAI_API_KEY", "API_COMPAT_KEY")
MAX_TOKEN_PROMPT = "Write integers 1 through 1000, separated by commas."
STOP_TOKEN = "<END>"
STOP_TOKEN_MSG = "<STOP_7B3>"

ITEM_TITLES = {
    1: "缓存读写用量",
    2: "输出上限与返回用量",
    3: "Responses 流式事件结构与解析兼容",
    4: "停止词",
    5: "工具调用及流式回填",
    6: "结构化输出 / Partial Mode / logprobs",
    7: "视频识别和图片输入形式",
    8: "非法参数校验",
}
ITEM_REQUEST_HINT = {
    1: "3 协议 × 15 次（含 3s 等待）= 45 次流式请求",
    2: "chat 5 + messages 4 + responses 2 = 11 次",
    3: "1 次 Responses 流式冒烟",
    4: "chat 4 + messages 2 = 6 次",
    5: "chat 1 + messages 首轮 1 + 回填 1 = 3 次",
    6: "messages 2 + chat partial 1 + chat logprobs 1 = 4 次",
    7: "视频 2 + 图片 2（字符串/对象各一）= 4 次（需素材）",
    8: "4 次负例",
}


# ====================================================================== 传输层
class Client:
    def __init__(self, url, key, model, timeout=300.0, insecure=False):
        self.url = url.rstrip("/")
        self.key = key
        self.model = model
        self.timeout = timeout
        self.ctx = None
        if insecure:
            import ssl
            self.ctx = ssl._create_unverified_context()
        self.requests = 0

    def headers(self, api, stream):
        h = {
            "Content-Type": "application/json",
            "User-Agent": "dsh-kimi-k31pro-feedback/1.0",
            "Accept": "text/event-stream" if stream else "application/json",
        }
        if api == "messages":
            h["x-api-key"] = self.key
            h["anthropic-version"] = "2023-06-01"
        else:
            h["Authorization"] = "Bearer " + self.key
        return h

    def post(self, api, payload):
        stream = bool(payload.get("stream"))
        url = "%s/%s" % (self.url, PROTO_PATHS[api])
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        req = urllib.request.Request(url, data=body, headers=self.headers(api, stream), method="POST")
        self.requests += 1
        t0 = time.time()
        resp = {
            "api": api, "url": url, "stream": stream, "status": None,
            "headers": {}, "raw": "", "json": None, "events": [], "error": None,
            "elapsed_ms": None, "ttft_ms": None, "request_id": None,
        }
        try:
            with urllib.request.urlopen(req, timeout=self.timeout, context=self.ctx) as r:
                resp["status"] = r.status
                resp["headers"] = _clean_headers(r.headers)
                if stream:
                    chunks, first = [], None
                    for line in r:
                        if first is None:
                            first = time.time()
                        chunks.append(line.decode("utf-8", "replace"))
                    resp["raw"] = "".join(chunks)
                    resp["elapsed_ms"] = round((time.time() - t0) * 1000, 1)
                    resp["ttft_ms"] = round((first - t0) * 1000, 1) if first else None
                else:
                    resp["raw"] = r.read().decode("utf-8", "replace")
                    resp["elapsed_ms"] = round((time.time() - t0) * 1000, 1)
                    resp["ttft_ms"] = resp["elapsed_ms"]
        except urllib.error.HTTPError as e:
            resp["status"] = e.code
            resp["headers"] = _clean_headers(e.headers)
            try:
                resp["raw"] = e.read().decode("utf-8", "replace")
            except Exception:
                pass
            resp["error"] = "HTTP %s" % e.code
            resp["elapsed_ms"] = round((time.time() - t0) * 1000, 1)
        except Exception as e:  # 网络/DNS/超时
            resp["error"] = "%s: %s" % (type(e).__name__, e)
            resp["elapsed_ms"] = round((time.time() - t0) * 1000, 1)

        if not stream:
            try:
                resp["json"] = json.loads(resp["raw"])
            except Exception:
                resp["json"] = None
        else:
            resp["events"] = parse_sse(resp["raw"])
        resp["request_id"] = _request_id(resp)
        return resp


def _clean_headers(hdrs):
    out = {}
    try:
        items = list(hdrs.items())
    except Exception:
        return out
    for k, v in items:
        lk = k.lower()
        if lk in ("authorization", "x-api-key", "cookie", "set-cookie"):
            continue
        out[lk] = v
    return out


def _request_id(resp):
    for name in REQUEST_ID_HEADERS:
        v = resp["headers"].get(name)
        if v:
            return v
    body = resp.get("json")
    if isinstance(body, dict):
        for k in ("id", "request_id", "requestId"):
            if isinstance(body.get(k), str):
                return body[k]
        err = body.get("error")
        if isinstance(err, dict) and isinstance(err.get("request_id"), str):
            return err["request_id"]
    return None


# ====================================================================== SSE / usage
def parse_sse(raw):
    """容忍三种写法：event: + data:、仅 data:（type 在体内）、[DONE]。"""
    events, cur = [], None
    for line in (raw or "").splitlines():
        if line.startswith("event:"):
            cur = line[6:].strip()
        elif line.startswith("data:"):
            data = line[5:].strip()
            if data == "[DONE]":
                events.append({"event": "done", "data": "[DONE]"})
                continue
            try:
                obj = json.loads(data)
            except Exception:
                continue
            name = cur or (obj.get("type") if isinstance(obj, dict) else None) or ""
            events.append({"event": name, "data": obj})
    return events


def usage_of(resp):
    """返回 (merged_usage, [(source, usage)])。
    chat     → 末块 choices 上的 usage
    responses→ response.completed 里的 response.usage
    messages → message_start 的 input 侧 + message_delta 的 output 侧
    """
    if not resp.get("stream"):
        body = resp.get("json") or {}
        u = body.get("usage") if isinstance(body, dict) else None
        return (u if isinstance(u, dict) else {}), ([("body", u)] if isinstance(u, dict) else [])
    parts = []
    for ev in resp.get("events") or []:
        d = ev["data"]
        if not isinstance(d, dict):
            continue
        if isinstance(d.get("usage"), dict) and d["usage"]:
            parts.append(("chunk", d["usage"]))
        r = d.get("response")
        if isinstance(r, dict) and isinstance(r.get("usage"), dict) and r["usage"]:
            parts.append(("response.completed", r["usage"]))
        m = d.get("message")
        if isinstance(m, dict) and isinstance(m.get("usage"), dict) and m["usage"]:
            parts.append(("message_start", m["usage"]))
    merged = {}
    for _, u in parts:
        _merge_usage(merged, u)
    return merged, parts


def _merge_usage(dst, src):
    for k, v in src.items():
        if isinstance(v, dict):
            _merge_usage(dst.setdefault(k, {}), v)
        elif k not in dst or dst[k] in (None, 0, 0.0):
            dst[k] = v


READ_KEYS = ("cached_tokens", "cache_read_input_tokens", "prompt_cache_hit_tokens",
             "cached_input_tokens", "cache_read_tokens")
WRITE_KEYS = ("cache_write_tokens", "cache_creation_input_tokens", "cache_write_input_tokens",
              "ephemeral_5m_input_tokens", "ephemeral_1h_input_tokens")


def find_field(obj, keys, path=""):
    """递归找第一个键名命中且为数值的字段，返回 (路径, 值)。"""
    if isinstance(obj, dict):
        for k, v in obj.items():
            p = "%s.%s" % (path, k) if path else k
            if k in keys and isinstance(v, (int, float)) and not isinstance(v, bool):
                return p, v
            hit = find_field(v, keys, p)
            if hit:
                return hit
    elif isinstance(obj, list):
        for i, v in enumerate(obj):
            hit = find_field(v, keys, "%s[%d]" % (path, i))
            if hit:
                return hit
    return None


def token_counts(usage):
    """(prompt/input, output) 双协议兼容。"""
    if not isinstance(usage, dict):
        return None, None
    pin = usage.get("prompt_tokens")
    if pin is None:
        pin = usage.get("input_tokens")
    pout = usage.get("completion_tokens")
    if pout is None:
        pout = usage.get("output_tokens")
    return pin, pout


def cache_view(usage):
    r = find_field(usage, READ_KEYS)
    w = find_field(usage, WRITE_KEYS)
    pin, pout = token_counts(usage)
    return {
        "read": r[1] if r else None, "read_path": r[0] if r else None,
        "write": w[1] if w else None, "write_path": w[0] if w else None,
        "prompt": pin, "output": pout,
    }


def completed(resp):
    """(是否有协议规定的结束信号, 说明)"""
    if not resp.get("stream"):
        if resp.get("status") != 200:
            return False, "HTTP %s" % resp.get("status")
        return (resp.get("json") is not None), "body"
    names = [ev["event"] for ev in resp.get("events") or []]
    for want in ("response.completed", "message_stop", "done"):
        if want in names:
            return True, want
    if any(n == "" for n in names) and resp.get("raw", "").strip():
        return True, "chunk-without-event-name"
    return False, "no terminal event"


# ====================================================================== 文本/结构提取
def text_of(resp):
    api = resp["api"]
    if not resp.get("stream"):
        body = resp.get("json") or {}
        if api == "chat":
            return _chat_msg_text(body)
        if api == "responses":
            return _responses_text(body)
        return _messages_blocks_text(body.get("content") or [])
    parts = []
    for ev in resp.get("events") or []:
        d = ev["data"]
        if not isinstance(d, dict):
            continue
        if api == "chat":
            for ch in d.get("choices") or []:
                c = (ch.get("delta") or {}).get("content")
                if isinstance(c, str):
                    parts.append(c)
        elif api == "responses":
            t = ev["event"] or d.get("type") or ""
            if t.endswith("output_text.delta") and isinstance(d.get("delta"), str):
                parts.append(d["delta"])
        else:
            if (d.get("type") == "content_block_delta"
                    and (d.get("delta") or {}).get("type") == "text_delta"):
                parts.append(d["delta"].get("text") or "")
    return "".join(parts)


def _chat_msg_text(body):
    try:
        msg = body["choices"][0]["message"]
    except Exception:
        return ""
    c = msg.get("content")
    if isinstance(c, str):
        return c
    if isinstance(c, list):
        return "".join(p.get("text", "") for p in c if isinstance(p, dict))
    return ""


def _responses_text(body):
    if not isinstance(body, dict):
        return ""
    if isinstance(body.get("output_text"), str):
        return body["output_text"]
    out = []
    for item in body.get("output") or []:
        if not isinstance(item, dict) or item.get("type") != "message":
            continue
        for c in item.get("content") or []:
            if isinstance(c, dict) and c.get("type") in ("output_text", "text"):
                out.append(c.get("text") or "")
    return "".join(out)


def _messages_blocks_text(blocks):
    out = []
    for b in blocks:
        if isinstance(b, dict) and b.get("type") == "text":
            out.append(b.get("text") or "")
    return "".join(out)


def messages_blocks(resp):
    """把 messages 响应（流式/非流式）还原成 content block 数组，供回填复用。"""
    if not resp.get("stream"):
        body = resp.get("json") or {}
        return list(body.get("content") or [])
    blocks = []
    for ev in resp.get("events") or []:
        d = ev["data"]
        if not isinstance(d, dict):
            continue
        t = d.get("type") or ev["event"]
        idx = d.get("index")
        if t == "content_block_start":
            cb = dict(d.get("content_block") or {})
            cb["index"] = idx
            blocks.append(cb)
        elif t == "content_block_delta":
            blk = next((b for b in blocks if b.get("index") == idx), None)
            if not blk:
                continue
            delta = d.get("delta") or {}
            dt = delta.get("type")
            if dt == "text_delta":
                blk["text"] = (blk.get("text") or "") + (delta.get("text") or "")
            elif dt == "thinking_delta":
                blk["thinking"] = (blk.get("thinking") or "") + (delta.get("thinking") or "")
            elif dt == "signature_delta":
                blk["signature"] = (blk.get("signature") or "") + (delta.get("signature") or "")
            elif dt == "input_json_delta":
                blk["_json"] = (blk.get("_json") or "") + (delta.get("partial_json") or "")
    for b in blocks:
        if b.get("_json"):
            try:
                b["input"] = json.loads(b["_json"])
            except Exception:
                pass
    return blocks


def replayable_blocks(blocks):
    """剥掉本地辅助字段，只留可回传的协议字段（不补造签名）。

    注意不要按「空值」过滤：tool_use 的 input 为空对象、thinking 的正文都可能合法为空，
    滤掉会让回填请求缺字段、误判成签名问题。
    """
    keep = ("type", "id", "name", "input", "text", "thinking", "signature", "data")
    out = []
    for b in blocks:
        c = {k: b[k] for k in keep if k in b and b[k] is not None}
        if c.get("type"):
            out.append(c)
    return out


def chat_tool_calls(resp):
    if not resp.get("stream"):
        body = resp.get("json") or {}
        try:
            return body["choices"][0]["message"].get("tool_calls") or []
        except Exception:
            return []
    acc = {}
    for ev in resp.get("events") or []:
        d = ev["data"]
        if not isinstance(d, dict):
            continue
        for ch in d.get("choices") or []:
            for tc in (ch.get("delta") or {}).get("tool_calls") or []:
                i = tc.get("index", 0)
                a = acc.setdefault(i, {"id": None, "type": "function",
                                       "function": {"name": "", "arguments": ""}})
                if tc.get("id"):
                    a["id"] = tc["id"]
                fn = tc.get("function") or {}
                if fn.get("name"):
                    a["function"]["name"] += fn["name"]
                if fn.get("arguments"):
                    a["function"]["arguments"] += fn["arguments"]
    return [acc[k] for k in sorted(acc)]


def stop_reason(resp):
    api = resp["api"]
    if not resp.get("stream"):
        body = resp.get("json") or {}
        if api == "chat":
            try:
                return body["choices"][0].get("finish_reason")
            except Exception:
                return None
        if api == "messages":
            return body.get("stop_reason")
        return _responses_status(resp)
    for ev in reversed(resp.get("events") or []):
        d = ev["data"]
        if not isinstance(d, dict):
            continue
        if api == "chat":
            for ch in d.get("choices") or []:
                if ch.get("finish_reason"):
                    return ch["finish_reason"]
        elif api == "messages":
            if d.get("type") == "message_delta":
                return (d.get("delta") or {}).get("stop_reason")
        else:
            r = d.get("response")
            if isinstance(r, dict):
                if r.get("status") == "incomplete":
                    return (r.get("incomplete_details") or {}).get("reason") or "incomplete"
                if r.get("status") == "completed":
                    return "completed"
    return None


def _responses_status(resp):
    """非流式 Responses 的终态：截断时返回 incomplete_details.reason，便于判定。"""
    body = resp.get("json") or {}
    if not isinstance(body, dict):
        return None
    if body.get("status") == "incomplete":
        return (body.get("incomplete_details") or {}).get("reason") or "incomplete"
    return body.get("status")


# ====================================================================== 用例记录
def mk_case(cid, item, api, desc, payload, resp, checks, verdict=None, note=""):
    if verdict is None:
        verdict = verdict_of(checks)
    ev = None
    if resp is not None:
        usage, _ = usage_of(resp)
        cv = cache_view(usage)
        ev = {
            "status": resp.get("status"),
            "request_id": resp.get("request_id"),
            "elapsed_ms": resp.get("elapsed_ms"),
            "ttft_ms": resp.get("ttft_ms"),
            "finish_or_stop": stop_reason(resp) if resp.get("status") == 200 else None,
            "usage": usage,
            "cache": cv,
            "text": text_of(resp)[:800],
            "raw_head": (resp.get("raw") or "")[:4000],
            "error": resp.get("error"),
        }
    return {
        "id": cid, "item": item, "protocol": api, "proto_cn": PROTO_CN.get(api, api),
        "desc": desc, "request": _redact_payload(payload), "response": ev,
        "checks": checks, "verdict": verdict, "note": note,
    }


def _redact_payload(payload):
    """媒体用例的 data URL 可达数 MB，落盘时只留占位，避免报告被 base64 淹没。"""
    if payload is None:
        return None
    try:
        clone = json.loads(json.dumps(payload, ensure_ascii=False))
    except Exception:
        return payload

    def walk(node):
        if isinstance(node, dict):
            for k, v in node.items():
                if isinstance(v, str) and v.startswith("data:") and len(v) > 256:
                    node[k] = "<data-url %s len=%d>" % (v.split(";")[0], len(v))
                else:
                    walk(v)
        elif isinstance(node, list):
            for v in node:
                walk(v)

    walk(clone)
    return clone


def verdict_of(checks):
    if any(c["ok"] is False for c in checks):
        return "FAIL"
    if any(c["ok"] is None for c in checks):
        return "WARN"
    return "PASS"


def chk(name, ok, detail=""):
    return {"name": name, "ok": ok, "detail": detail}


def print_case(c):
    mark = {"PASS": "PASS", "FAIL": "FAIL", "WARN": "WARN", "SKIP": "SKIP"}.get(c["verdict"], "????")
    brief = "; ".join("%s=%s" % (k["name"], k["detail"]) for k in c["checks"] if k["ok"] is False) or \
            "; ".join("%s=%s" % (k["name"], k["detail"]) for k in c["checks"])[:110]
    print("  [%s] %-26s %-8s %s" % (mark, c["id"], c["proto_cn"], brief[:150]))
    sys.stdout.flush()


# ====================================================================== 1 缓存用量
REFERENCE_TAG = "KIMI_CACHE_REFERENCE_A"


def cache_prefix(group, sample):
    tag = "KIMI_CACHE_FRESH_%s" % sample if group == "fresh" else REFERENCE_TAG
    lines = [tag, "Synthetic reference data for cache observation. The user supplies the final output task."]
    lines += ["record-%04d willow cedar birch maple pine oak elm ash fir spruce" % i for i in range(512)]
    return "\n".join(lines)


def cache_payload(api, group, sample, model):
    prefix = cache_prefix(group, sample)
    answer = "CACHE_TAIL_%s" % sample if group == "tail" else "CACHE_READY"
    user = {"role": "user", "content": "Reply with exactly %s." % answer}
    body = {"model": model, "stream": True}
    cache = {"mode": "implicit", "ttl": "5m"}
    if api == "chat":
        body.update(messages=[{"role": "system", "content": prefix}, user],
                    reasoning_effort="low", max_completion_tokens=4096,
                    stream_options={"include_usage": True}, prompt_cache_options=cache)
    elif api == "responses":
        body.update(input=[user], instructions=prefix, reasoning={"effort": "low"},
                    max_output_tokens=4096, prompt_cache_options=cache)
    else:
        body.update(messages=[user], system=prefix, output_config={"effort": "low"},
                    max_tokens=4096, cache_control={"type": "ephemeral", "ttl": "5m"})
    return body


CACHE_SEQUENCE = ([("warm", "%02d" % i) for i in range(3)]
                  + [("repeat", "%02d" % i) for i in range(5)]
                  + [("tail", "%02d" % i) for i in range(3)]
                  + [("fresh", "%02d" % i) for i in range(4)])


def run_item1(client, args):
    cases, summary = [], {}
    for api in ("chat", "responses", "messages"):
        stats = {"n": 0, "ok": 0, "no_usage": 0, "no_read": 0, "no_write": 0,
                 "fail": 0, "fail_reasons": [], "hits": 0}
        print("\n[1] %s · %s 缓存序列（15 次）" % (PROTO_CN[api], api))
        for group, sample in CACHE_SEQUENCE:
            if group == "repeat" and sample == "00":
                time.sleep(3)  # 反馈单：等待 3 秒再重复
            payload = cache_payload(api, group, sample, client.model)
            resp = client.post(api, payload)
            cid = "1.%s.%s.%s" % (api, group, sample)
            stats["n"] += 1
            checks = []
            if resp["status"] != 200:
                stats["fail"] += 1
                stats["fail_reasons"].append("%s HTTP %s" % (cid, resp["status"]))
                checks.append(chk("http", False, str(resp["status"])))
                cases.append(mk_case(cid, 1, api, "%s/%s" % (group, sample), payload, resp, checks))
                print_case(cases[-1])
                continue
            done, how = completed(resp)
            usage, _ = usage_of(resp)
            cv = cache_view(usage)
            checks.append(chk("terminal", done, how))
            checks.append(chk("usage", bool(usage), "present" if usage else "missing"))
            read_ok = cv["read"] is not None and cv["read"] >= 0
            write_ok = cv["write"] is not None and cv["write"] >= 0
            checks.append(chk("read", read_ok if cv["read"] is not None else False,
                              "%s" % (cv["read"] if cv["read"] is not None else "absent")))
            checks.append(chk("write", write_ok if cv["write"] is not None else False,
                              "%s" % (cv["write"] if cv["write"] is not None else "absent")))
            if not usage:
                stats["no_usage"] += 1
            if cv["read"] is None:
                stats["no_read"] += 1
            if cv["write"] is None:
                stats["no_write"] += 1
            if (cv["read"] or 0) > 0:
                stats["hits"] += 1
            if not done or not usage:
                stats["fail"] += 1
                stats["fail_reasons"].append("%s %s" % (cid, "no-terminal" if not done else "no-usage"))
            cases.append(mk_case(cid, 1, api, "%s/%s" % (group, sample), payload, resp, checks))
            print_case(cases[-1])
        summary[api] = stats
    agg = {}
    for api, s in summary.items():
        verdict = "FAIL" if (s["no_read"] or s["no_write"] or s["fail"]) else "PASS"
        agg[api] = verdict
    cases.append(mk_case("1.summary", 1, "-", "每协议 15 次统计", None, None,
                         [chk("chat", agg["chat"] == "PASS", _fmt_cache(summary["chat"])),
                          chk("responses", agg["responses"] == "PASS", _fmt_cache(summary["responses"])),
                          chk("messages", agg["messages"] == "PASS", _fmt_cache(summary["messages"]))]))
    return cases, {"verdict": "FAIL" if "FAIL" in agg.values() else "PASS",
                   "summary": {k: _fmt_cache(v) for k, v in summary.items()}, "stats": summary}


def _fmt_cache(s):
    return "n=%d 完整=%d 缺读=%d 缺写=%d 有读数=%d 失败=%d" % (
        s["n"], max(s["n"] - s["fail"], 0), s["no_read"], s["no_write"], s["hits"], s["fail"])


# ====================================================================== 2 输出上限
def maxout_payload(api, limit, stream, model):
    if api == "chat":
        p = {"messages": [{"role": "user", "content": MAX_TOKEN_PROMPT}],
             "stream": stream, "max_completion_tokens": limit, "model": model}
        if stream:
            p["stream_options"] = {"include_usage": True}
        return p
    if api == "messages":
        return {"messages": [{"role": "user", "content": MAX_TOKEN_PROMPT}],
                "stream": stream, "max_tokens": limit, "model": model}
    return {"input": "Explain the difference between a token and a streaming network chunk.",
            "stream": stream, "max_output_tokens": limit, "model": model}


LIMIT_MATRIX = [
    ("chat", 32, False), ("chat", 32, True), ("chat", 128, False), ("chat", 128, True),
    ("chat", 16, False),
    ("messages", 32, False), ("messages", 32, True),
    ("messages", 128, False), ("messages", 128, True),
    ("responses", 32, False), ("responses", 32, True),
]

TRUNCATED = {
    "chat": {"length"},
    "messages": {"max_tokens"},
    "responses": {"max_output_tokens", "incomplete"},
}


def run_item2(client, args):
    cases, bad = [], []
    print("\n[2] 输出上限与返回用量")
    for api, limit, stream in LIMIT_MATRIX:
        payload = maxout_payload(api, limit, stream, client.model)
        resp = client.post(api, payload)
        cid = "2.%s.%d.%s" % (api, limit, "stream" if stream else "plain")
        checks = []
        if resp["status"] != 200:
            checks.append(chk("http", False, "%s %s" % (resp["status"], resp["error"] or "")))
            c = mk_case(cid, 2, api, "上限 %d %s" % (limit, "流式" if stream else "普通"), payload, resp, checks)
            cases.append(c)
            print_case(c)
            bad.append("%s HTTP %s" % (cid, resp["status"]))
            continue
        usage, _ = usage_of(resp)
        _, out = token_counts(usage)
        reason = stop_reason(resp)
        over = out is not None and out > limit
        checks.append(chk("http", True, "200"))
        checks.append(chk("usage", out is not None, "%s" % out))
        checks.append(chk("within_limit", not over, "%s/%s" % (out, limit)))
        checks.append(chk("truncated", reason in TRUNCATED[api], "%s" % reason))
        c = mk_case(cid, 2, api, "上限 %d %s" % (limit, "流式" if stream else "普通"), payload, resp, checks)
        cases.append(c)
        print_case(c)
        if c["verdict"] != "PASS":
            bad.append(cid)
    return cases, {"verdict": "FAIL" if bad else "PASS", "failed": bad}


# ====================================================================== 3 Responses 流式结构
def run_item3(client, args):
    print("\n[3] Responses 流式事件结构与解析兼容")
    payload = {"input": "Reply with exactly READY.", "stream": True,
               "max_output_tokens": 4096, "model": client.model}
    resp = client.post("responses", payload)
    checks = []
    cid = "3.responses.stream"
    if resp["status"] != 200:
        checks.append(chk("http", False, str(resp["status"])))
        c = mk_case(cid, 3, "responses", "流式冒烟", payload, resp, checks)
        print_case(c)
        return [c], {"verdict": "FAIL", "detail": "HTTP %s" % resp["status"]}

    events = resp["events"]
    names = [ev["event"] for ev in events]
    has_completed = "response.completed" in names
    item_nulls = [ev for ev in events
                  if isinstance(ev["data"], dict) and "item" in ev["data"] and ev["data"]["item"] is None]
    created = next((ev for ev in events if (ev["event"] or "").endswith("response.created")), None)
    initial_output = None
    if created and isinstance(created["data"], dict):
        r = created["data"].get("response")
        if isinstance(r, dict):
            initial_output = r.get("output")
    strict_ok = has_completed and isinstance(initial_output, list) and not item_nulls
    reason_deltas = [ev for ev in events if (ev["event"] or "").endswith("reasoning_summary_text.delta")]
    missing_summary_index = [ev for ev in reason_deltas
                             if isinstance(ev["data"], dict) and "summary_index" not in ev["data"]]
    text = text_of(resp)

    checks.append(chk("http", True, "200"))
    checks.append(chk("response.completed", has_completed, "yes" if has_completed else "absent"))
    checks.append(chk("item_null", not item_nulls, "%d 处 item:null" % len(item_nulls)))
    checks.append(chk("initial_output_null", isinstance(initial_output, list),
                      "null" if initial_output is None else type(initial_output).__name__))
    checks.append(chk("summary_index", not missing_summary_index,
                      "%d/%d 条 reasoning_summary_text.delta 缺字段"
                      % (len(missing_summary_index), len(reason_deltas)) if reason_deltas else "无该事件"))
    checks.append(chk("text", text.strip() == "READY", repr(text.strip()[:40])))
    checks.append(chk("strict_client_parse", strict_ok,
                      "严格客户端可按对象/数组校验" if strict_ok else "严格客户端会判解析失败"))
    c = mk_case(cid, 3, "responses", "流式冒烟 + 事件字段", payload, resp, checks)
    print_case(c)
    return [c], {"verdict": c["verdict"],
                 "detail": "completed=%s item_null=%d summary_index_missing=%d strict=%s"
                           % (has_completed, len(item_nulls), len(missing_summary_index), strict_ok)}


# ====================================================================== 4 停止词
def stop_chat_payload(stream, stop, model):
    p = {"messages": [{"role": "user",
                       "content": "Copy exactly the data after DATA, without Markdown or commentary.\n"
                                  "DATA\nALPHA<END>OMEGA"}],
         "reasoning_effort": "low", "max_completion_tokens": 4096,
         "stream": stream, "stop": stop, "model": model}
    if stream:
        p["stream_options"] = {"include_usage": True}
    return p


def stop_messages_payload(stream, model):
    return {"messages": [{"role": "user",
                          "content": "Repeat exactly ALPHA<STOP_7B3>OMEGA, with no other text."}],
            "stream": stream, "max_tokens": 4096,
            "stop_sequences": [STOP_TOKEN_MSG], "model": model}


def run_item4(client, args):
    cases, bad = [], []
    print("\n[4] 停止词")
    for stream, stop in ((False, STOP_TOKEN), (True, STOP_TOKEN),
                         (False, [STOP_TOKEN]), (True, [STOP_TOKEN])):
        payload = stop_chat_payload(stream, stop, client.model)
        resp = client.post("chat", payload)
        cid = "4.chat.%s.%s" % ("stream" if stream else "plain",
                                "array" if isinstance(stop, list) else "string")
        checks = []
        if resp["status"] != 200:
            checks.append(chk("http", False, str(resp["status"])))
        else:
            text = text_of(resp)
            checks.append(chk("http", True, "200"))
            checks.append(chk("stopped", STOP_TOKEN not in text, "含停止词" if STOP_TOKEN in text else "已截断"))
            checks.append(chk("no_tail", "OMEGA" not in text, "含 OMEGA" if "OMEGA" in text else "无尾段"))
            checks.append(chk("finish", stop_reason(resp) == "stop", "%s" % stop_reason(resp)))
            checks.append(chk("text", bool(text.strip()), repr(text.strip()[:40])))
        c = mk_case(cid, 4, "chat", "stop=%s" % ("数组" if isinstance(stop, list) else "字符串"),
                    payload, resp, checks)
        cases.append(c)
        print_case(c)
        if c["verdict"] != "PASS":
            bad.append(cid)

    for stream in (False, True):
        payload = stop_messages_payload(stream, client.model)
        resp = client.post("messages", payload)
        cid = "4.messages.%s" % ("stream" if stream else "plain")
        checks = []
        if resp["status"] != 200:
            checks.append(chk("http", False, str(resp["status"])))
        else:
            text = text_of(resp)
            echo = _messages_stop_sequence(resp)
            checks.append(chk("http", True, "200"))
            checks.append(chk("stopped", STOP_TOKEN_MSG not in text,
                              "含停止词" if STOP_TOKEN_MSG in text else "已截断"))
            checks.append(chk("no_tail", "OMEGA" not in text, "含 OMEGA" if "OMEGA" in text else "无尾段"))
            checks.append(chk("stop_reason", stop_reason(resp) == "stop_sequence", "%s" % stop_reason(resp)))
            checks.append(chk("stop_sequence_echo", echo == STOP_TOKEN_MSG, "%s" % echo))
        c = mk_case(cid, 4, "messages", "stop_sequences", payload, resp, checks)
        cases.append(c)
        print_case(c)
        if c["verdict"] != "PASS":
            bad.append(cid)
    return cases, {"verdict": "FAIL" if bad else "PASS", "failed": bad}


def _messages_stop_sequence(resp):
    if not resp.get("stream"):
        body = resp.get("json") or {}
        return body.get("stop_sequence")
    for ev in resp.get("events") or []:
        d = ev["data"]
        if isinstance(d, dict) and d.get("type") == "message_delta":
            v = (d.get("delta") or {}).get("stop_sequence")
            if v:
                return v
        if isinstance(d, dict) and isinstance(d.get("usage"), dict) and d.get("stop_sequence"):
            return d["stop_sequence"]
    return None


# ====================================================================== 5 工具调用
CALC_TOOL = {"type": "function",
             "function": {"name": "Calculator",
                          "description": "计算器，只支持单个算术表达式的求值",
                          "parameters": {"type": "object",
                                         "properties": {"expr": {"type": "string",
                                                                 "description": "算术表达式，支持四则运算、指数运算、对数函数、三角函数，使用 javascript 语法"}},
                                         "required": ["expr"]}}}
LOOKUP_TOOL = {"name": "lookup_stock",
               "description": "Read stock for a SKU. Use the tool result, then reply with only the numeric stock.",
               "input_schema": {"type": "object", "properties": {"sku": {"type": "string", "enum": ["SKU-A"]}},
                                "required": ["sku"], "additionalProperties": False}}


def run_item5(client, args):
    cases, bad = [], []
    print("\n[5] 工具调用及流式回填")

    # 5.1 chat 动态工具 + tool_choice=required（反馈单原样：tools 放在 system 消息里）
    payload = {"messages": [
        {"role": "system", "content": "你是一个乐于助人的助手。"},
        {"role": "user", "content": "帮我计算一下 23 * 47 的结果。"},
        {"role": "system", "tools": [CALC_TOOL]},
    ], "max_completion_tokens": 8192, "stream": True,
        "stream_options": {"include_usage": True},
        "tool_choice": "required", "model": client.model}
    resp = client.post("chat", payload)
    checks = []
    if resp["status"] != 200:
        checks.append(chk("http", False, str(resp["status"])))
        calls = []
    else:
        calls = chat_tool_calls(resp)
        text = text_of(resp)
        name = (calls[0].get("function") or {}).get("name") if calls else None
        raw_args = (calls[0].get("function") or {}).get("arguments") if calls else ""
        try:
            parsed = json.loads(raw_args) if raw_args else None
        except Exception:
            parsed = None
        checks.append(chk("http", True, "200"))
        checks.append(chk("tool_call", bool(calls), "%d 个" % len(calls)))
        checks.append(chk("tool_name", name == "Calculator", "%s" % name))
        checks.append(chk("args_json", isinstance(parsed, dict), (raw_args or "")[:60]))
        expr = (parsed or {}).get("expr", "") if isinstance(parsed, dict) else ""
        checks.append(chk("args_content", ("23" in expr and "47" in expr), expr[:60] or "空"))
        checks.append(chk("not_in_text", not (text.strip() and not calls), repr(text.strip()[:40])))
    c = mk_case("5.chat.required", 5, "chat", "动态工具 tool_choice=required", payload, resp, checks)
    cases.append(c)
    print_case(c)
    if c["verdict"] != "PASS":
        bad.append(c["id"])

    # 5.2 messages 首轮：tool_use + thinking 签名
    payload2 = {"messages": [{"role": "user",
                              "content": "Use lookup_stock to get stock for SKU-A. After the tool result, "
                                         "reply with only the stock number."}],
                "stream": True, "max_tokens": 4096, "tools": [LOOKUP_TOOL],
                "tool_choice": {"type": "auto"}, "model": client.model}
    resp2 = client.post("messages", payload2)
    blocks = messages_blocks(resp2) if resp2["status"] == 200 else []
    uses = [b for b in blocks if b.get("type") == "tool_use"]
    thinks = [b for b in blocks if b.get("type") in ("thinking", "redacted_thinking")]
    signed = [b for b in thinks if b.get("signature")]
    checks = []
    if resp2["status"] != 200:
        checks.append(chk("http", False, str(resp2["status"])))
    else:
        checks.append(chk("http", True, "200"))
        checks.append(chk("tool_use", bool(uses), "%d 个" % len(uses)))
        checks.append(chk("tool_name", bool(uses) and uses[0].get("name") == "lookup_stock",
                          uses[0].get("name") if uses else "无"))
        checks.append(chk("thinking", bool(thinks), "%d 块" % len(thinks)))
        checks.append(chk("signature", bool(signed) and len(signed) == len(thinks),
                          "%d/%d 块有签名" % (len(signed), len(thinks))))
    c2 = mk_case("5.messages.round1", 5, "messages", "工具首轮 + thinking 签名", payload2, resp2, checks)
    cases.append(c2)
    print_case(c2)
    if c2["verdict"] != "PASS":
        bad.append(c2["id"])

    # 5.3 messages 回填：只用首轮真实返回的块，缺签名就如实失败
    if uses:
        blocks_back = replayable_blocks(blocks)
        use = uses[0]
        follow = [
            {"role": "user",
             "content": "Use lookup_stock to get stock for SKU-A. After the tool result, "
                        "reply with only the stock number."},
            {"role": "assistant", "content": blocks_back},
            {"role": "user", "content": [{"type": "tool_result", "tool_use_id": use.get("id"),
                                          "content": "42"}]},
        ]
        payload3 = {"messages": follow, "stream": False, "max_tokens": 4096,
                    "tools": [LOOKUP_TOOL], "model": client.model}
        resp3 = client.post("messages", payload3)
        checks3 = []
        if resp3["status"] != 200:
            checks3.append(chk("http", False, str(resp3["status"])))
            body = (resp3.get("raw") or "")[:300]
            checks3.append(chk("signature_replay", False, "回填被拒：%s" % body.replace("\n", " ")[:150]))
        else:
            text3 = text_of(resp3)
            checks3.append(chk("http", True, "200"))
            checks3.append(chk("answer", "42" in text3, repr(text3.strip()[:60])))
            checks3.append(chk("signature_replay", bool(signed), "首轮签名可回传" if signed else "首轮无签名"))
        c3 = mk_case("5.messages.round2", 5, "messages", "thinking 状态回填", payload3, resp3, checks3)
        cases.append(c3)
        print_case(c3)
        if c3["verdict"] != "PASS":
            bad.append(c3["id"])
    return cases, {"verdict": "FAIL" if bad else "PASS", "failed": bad}


# ====================================================================== 6 结构化输出
OUTPUT_SCHEMA = {"type": "object",
                 "properties": {"marker": {"type": "string"}, "count": {"type": "integer"}},
                 "required": ["marker", "count"], "additionalProperties": False}


def schema_payload(stream, model):
    p = {"messages": [{"role": "user",
                       "content": "Set marker to GREEN and count to the number of successes in "
                                  "[success, failed, success, success]. Return only JSON."}],
         "stream": stream, "max_tokens": 4096,
         "output_config": {"format": {"type": "json_schema", "schema": OUTPUT_SCHEMA}},
         "model": model}
    if stream:
        p["stream_options"] = {"include_usage": True}
    return p


def run_item6(client, args):
    cases, bad = [], []
    print("\n[6] 结构化输出 / Partial Mode / logprobs")
    for stream in (False, True):
        payload = schema_payload(stream, client.model)
        resp = client.post("messages", payload)
        cid = "6.messages.schema.%s" % ("stream" if stream else "plain")
        checks = []
        if resp["status"] != 200:
            err = (resp.get("raw") or "")[:200].replace("\n", " ")
            checks.append(chk("http", False, "%s %s" % (resp["status"], err)))
        else:
            text = text_of(resp)
            obj = _extract_json(text)
            checks.append(chk("http", True, "200"))
            checks.append(chk("json", isinstance(obj, dict), (text.strip()[:60] or "空")))
            checks.append(chk("marker", isinstance(obj, dict) and obj.get("marker") == "GREEN",
                              "%s" % (obj or {}).get("marker")))
            checks.append(chk("count", isinstance(obj, dict) and obj.get("count") == 3,
                              "%s" % (obj or {}).get("count")))
        c = mk_case(cid, 6, "messages", "output_config.format json_schema", payload, resp, checks)
        cases.append(c)
        print_case(c)
        if c["verdict"] != "PASS":
            bad.append(cid)

    # 6.2 Partial Mode：给定前缀继续生成
    payload = {"messages": [
        {"role": "user", "content": "请只输出 JSON：{\"marker\":\"databao-prefill\",\"answer\":42}"},
        {"role": "assistant", "partial": True, "content": "{\"marker\":\"databao-prefill\",\"answer\":"},
    ], "max_completion_tokens": 8192, "stream": False, "model": client.model}
    resp = client.post("chat", payload)
    checks = []
    if resp["status"] != 200:
        checks.append(chk("http", False, str(resp["status"])))
    else:
        text = text_of(resp).strip()
        checks.append(chk("http", True, "200"))
        checks.append(chk("continue", text.startswith("42"), repr(text[:40])))
        checks.append(chk("no_echo", "databao-prefill" not in text, "未重复前缀" if "databao-prefill" not in text else "重复了前缀"))
    c = mk_case("6.chat.partial", 6, "chat", "Partial Mode 前缀续写", payload, resp, checks)
    cases.append(c)
    print_case(c)
    if c["verdict"] != "PASS":
        bad.append(c["id"])

    # 6.3 logprobs
    payload = {"messages": [{"role": "user", "content": "Reply with exactly READY."}],
               "stream": False, "max_completion_tokens": 4096,
               "logprobs": True, "top_logprobs": 2, "model": client.model}
    resp = client.post("chat", payload)
    checks = []
    if resp["status"] != 200:
        checks.append(chk("http", False, str(resp["status"])))
    else:
        lp = ((resp.get("json") or {}).get("choices") or [{}])[0].get("logprobs")
        content = (lp or {}).get("content") if isinstance(lp, dict) else None
        has_prob = bool(content) and all(isinstance(x.get("logprob"), (int, float)) for x in content
                                         if isinstance(x, dict))
        has_top = bool(content) and all(x.get("top_logprobs") for x in content if isinstance(x, dict))
        checks.append(chk("http", True, "200"))
        checks.append(chk("logprobs_present", bool(content), "%d tokens" % len(content or [])))
        checks.append(chk("logprob_values", has_prob, "概率齐全" if has_prob else "缺概率"))
        checks.append(chk("top_logprobs", has_top, "备选齐全" if has_top else "缺备选"))
    c = mk_case("6.chat.logprobs", 6, "chat", "logprobs=true top_logprobs=2", payload, resp, checks)
    cases.append(c)
    print_case(c)
    if c["verdict"] != "PASS":
        bad.append(c["id"])
    return cases, {"verdict": "FAIL" if bad else "PASS", "failed": bad}


def _extract_json(text):
    s = (text or "").strip()
    if not s:
        return None
    try:
        return json.loads(s)
    except Exception:
        m = re.search(r"\{.*\}", s, re.S)
        if m:
            try:
                return json.loads(m.group(0))
            except Exception:
                return None
    return None


# ====================================================================== 7 媒体
def media_data_url(path, mime):
    return "data:%s;base64,%s" % (mime, base64.b64encode(Path(path).read_bytes()).decode())


def run_item7(client, args):
    print("\n[7] 视频识别和图片输入形式")
    md = Path(args.media_dir)
    v_a, v_b, img = md / args.video_a, md / args.video_b, md / args.image
    missing = [str(p) for p in (v_a, v_b, img) if not p.exists()]
    if missing:
        note = "素材缺失，整项跳过：%s（--media-dir 指向素材目录）" % ", ".join(missing)
        print("  [SKIP] 7.%s" % note)
        return [mk_case("7.skip", 7, "-", "媒体素材缺失", None, None,
                        [chk("media_files", None, note)], verdict="SKIP")], \
               {"verdict": "SKIP", "detail": note}

    cases, bad = [], []
    video_prompt = ("Watch the entire video. Read each distinct three-digit number in chronological "
                    "order. Reply only with the numbers separated by commas, without spaces. "
                    "Do not sort numerically.")
    expect = {"video-a": [482, 731, 956], "video-b": [956, 731, 482]}
    for kind, path, stream in (("video-a", v_a, False), ("video-b", v_b, True)):
        content = [{"type": "video_url",
                    "video_url": {"url": media_data_url(path, "video/mp4")}},
                   {"type": "text", "text": video_prompt}]
        payload = {"messages": [{"role": "user", "content": content}], "stream": stream,
                   "reasoning_effort": "low", "max_completion_tokens": 2048, "model": client.model}
        if stream:
            payload["stream_options"] = {"include_usage": True}
        resp = client.post("chat", payload)
        checks = []
        if resp["status"] != 200:
            checks.append(chk("http", False, str(resp["status"])))
        else:
            nums = [int(x) for x in re.findall(r"\d+", text_of(resp))]
            ok = nums == expect[kind]
            checks.append(chk("http", True, "200"))
            checks.append(chk("numbers", ok, "%s 期望 %s" % (nums, expect[kind])))
        c = mk_case("7.%s" % kind, 7, "chat", "video_url 抽帧读数", payload, resp, checks)
        cases.append(c)
        print_case(c)
        if c["verdict"] != "PASS":
            bad.append(c["id"])

    img_prompt = "Read the two-digit number in the image. Reply with only those two digits."
    for form in ("string", "object"):
        url = media_data_url(img, "image/png")
        image_part = ({"type": "image_url", "image_url": url} if form == "string"
                      else {"type": "image_url", "image_url": {"url": url}})
        payload = {"messages": [{"role": "user", "content": [
            {"type": "text", "text": img_prompt}, image_part]}],
            "reasoning_effort": "low", "max_completion_tokens": 4096,
            "stream": False, "model": client.model}
        resp = client.post("chat", payload)
        checks = []
        if resp["status"] != 200:
            checks.append(chk("http", False, str(resp["status"])))
            verdict = None
        else:
            text = text_of(resp).strip()
            checks.append(chk("http", True, "200"))
            checks.append(chk("digits", bool(re.fullmatch(r"\d{2}", text)), repr(text[:20])))
            verdict = None
        c = mk_case("7.image.%s" % form, 7, "chat",
                    "image_url %s 形式" % ("字符串" if form == "string" else "对象"), payload, resp, checks)
        # 字符串形式在反馈单里是"兼容性观察"，不据此判 FAIL
        if form == "string" and c["verdict"] == "FAIL":
            c["verdict"] = "WARN"
            c["note"] = "字符串形式属兼容性观察（反馈单：4/4 返回 502）"
        cases.append(c)
        print_case(c)
        if c["verdict"] == "FAIL":
            bad.append(c["id"])
    return cases, {"verdict": "FAIL" if bad else "PASS", "failed": bad}


# ====================================================================== 8 非法参数
def run_item8(client, args):
    cases, bad = [], []
    print("\n[8] 非法参数校验")
    matrix = [
        ("8.chat.stream_type", "chat",
         {"messages": [{"role": "user", "content": "Reply with exactly READY."}],
          "stream": {"invalid": True}, "max_completion_tokens": 4096, "model": client.model},
         "stream 应为布尔，传对象"),
        ("8.chat.temperature_type", "chat",
         {"messages": [{"role": "user", "content": "Reply with exactly READY."}],
          "stream": False, "max_completion_tokens": 4096,
          "temperature": {"invalid": True}, "model": client.model},
         "temperature 应为数值，传对象"),
        ("8.responses.stream_type", "responses",
         {"input": "Reply with exactly READY.", "stream": "yes",
          "max_output_tokens": 4096, "model": client.model},
         "stream 应为布尔，传字符串"),
        ("8.messages.missing_messages", "messages",
         {"stream": False, "max_tokens": 4096, "model": client.model},
         "缺少必填 messages"),
    ]
    for cid, api, payload, desc in matrix:
        resp = client.post(api, payload)
        checks = []
        if resp["status"] == 400:
            err = _error_field(resp)
            checks.append(chk("http", True, "400"))
            checks.append(chk("field_hint", bool(err), err or "无字段提示"))
        elif resp["status"] is None:
            checks.append(chk("http", False, resp.get("error") or "无响应"))
        else:
            checks.append(chk("http", False, "%s（应 400）" % resp["status"]))
        c = mk_case(cid, 8, api, desc, payload, resp, checks)
        cases.append(c)
        print_case(c)
        if c["verdict"] != "PASS":
            bad.append(cid)
    return cases, {"verdict": "FAIL" if bad else "PASS", "failed": bad}


def _error_field(resp):
    body = resp.get("json") or {}
    err = body.get("error") if isinstance(body, dict) else None
    if isinstance(err, dict):
        for k in ("param", "field", "type", "message"):
            v = err.get(k)
            if isinstance(v, str) and v:
                return "%s=%s" % (k, v[:80])
    raw = (resp.get("raw") or "").strip()
    return raw[:120] if raw else None


# ====================================================================== 自检
def self_test():
    """离线校验：不联网，只验判定逻辑本身。"""
    print("离线自检（不发送任何请求）")
    ok = True

    def check(name, cond, detail=""):
        nonlocal ok
        print("  [%s] %-38s %s" % ("OK" if cond else "BAD", name, detail))
        ok = ok and bool(cond)

    # payload 构造
    for api in PROTO_PATHS:
        p = cache_payload(api, "repeat", "00", DEFAULT_MODEL)
        check("cache_payload[%s] stream+model" % api, p.get("stream") is True and p.get("model"))
    check("cache_payload[chat] system 前缀",
          cache_payload("chat", "warm", "00", "m")["messages"][0]["role"] == "system")
    check("cache_payload[messages] system 字段",
          "system" in cache_payload("messages", "warm", "00", "m"))
    check("cache_payload[responses] instructions",
          "instructions" in cache_payload("responses", "warm", "00", "m"))
    check("cache 前缀 >1024 token 量级",
          len(cache_prefix("repeat", "00")) > 30000, "%d chars" % len(cache_prefix("repeat", "00")))

    # SSE 解析：Responses 的 item:null 形态
    sse = (
        "event: response.created\n"
        'data: {"type":"response.created","response":{"id":"r1","output":null}}\n\n'
        "event: response.reasoning_summary_text.delta\n"
        'data: {"type":"response.reasoning_summary_text.delta","delta":"think"}\n\n'
        "event: response.output_text.delta\n"
        'data: {"type":"response.output_text.delta","delta":"READY"}\n\n'
        "event: response.completed\n"
        'data: {"type":"response.completed","item":null,"response":{"id":"r1","status":"completed",'
        '"output":[{"type":"message","content":[{"type":"output_text","text":"READY"}]}],'
        '"usage":{"input_tokens":7,"output_tokens":2,"input_tokens_details":{"cached_tokens":0}}}}\n\n'
    )
    resp = {"api": "responses", "stream": True, "events": parse_sse(sse), "raw": sse,
            "status": 200, "json": None}
    check("sse 事件计数", len(resp["events"]) == 4, "%d" % len(resp["events"]))
    check("sse 完成事件识别", completed(resp)[0] is True, completed(resp)[1])
    check("sse 文本抽取", text_of(resp) == "READY", repr(text_of(resp)))
    usage, _ = usage_of(resp)
    cv = cache_view(usage)
    check("responses usage 读字段", cv["read"] == 0 and cv["read_path"], str(cv["read_path"]))
    check("responses 输出 token", cv["output"] == 2, str(cv["output"]))

    # messages：message_start + message_delta 合并
    msg_sse = (
        "event: message_start\n"
        'data: {"type":"message_start","message":{"id":"m1","usage":{"input_tokens":30,'
        '"cache_read_input_tokens":0,"cache_creation_input_tokens":30,"output_tokens":0}}}\n\n'
        "event: content_block_start\n"
        'data: {"type":"content_block_start","index":0,"content_block":{"type":"thinking","thinking":""}}\n\n'
        "event: content_block_delta\n"
        'data: {"type":"content_block_delta","index":0,"delta":{"type":"thinking_delta","thinking":"hmm"}}\n\n'
        "event: content_block_delta\n"
        'data: {"type":"content_block_delta","index":0,"delta":{"type":"signature_delta","signature":"sig"}}\n\n'
        "event: content_block_start\n"
        'data: {"type":"content_block_start","index":1,"content_block":{"type":"tool_use","id":"tu1",'
        '"name":"lookup_stock","input":{}}}\n\n'
        "event: content_block_delta\n"
        'data: {"type":"content_block_delta","index":1,"delta":{"type":"input_json_delta",'
        '"partial_json":"{\\"sku\\":\\"SKU-A\\"}"}}\n\n'
        "event: message_delta\n"
        'data: {"type":"message_delta","delta":{"stop_reason":"tool_use","stop_sequence":null},'
        '"usage":{"output_tokens":12}}\n\n'
        "event: message_stop\n"
        'data: {"type":"message_stop"}\n\n'
    )
    r2 = {"api": "messages", "stream": True, "events": parse_sse(msg_sse), "raw": msg_sse,
          "status": 200, "json": None}
    u2, _ = usage_of(r2)
    cv2 = cache_view(u2)
    check("messages usage 合并 input", cv2["prompt"] == 30, str(cv2["prompt"]))
    check("messages usage 合并 output", cv2["output"] == 12, str(cv2["output"]))
    check("messages 写字段识别", cv2["write"] == 30, str(cv2["write_path"]))
    blocks = messages_blocks(r2)
    uses = [b for b in blocks if b.get("type") == "tool_use"]
    thinks = [b for b in blocks if b.get("type") == "thinking"]
    check("messages tool_use 还原", bool(uses) and uses[0].get("input", {}).get("sku") == "SKU-A",
          str(uses[0].get("input") if uses else None))
    check("messages thinking 签名", bool(thinks) and thinks[0].get("signature") == "sig",
          str(thinks[0].get("signature") if thinks else None))
    check("messages stop_reason", stop_reason(r2) == "tool_use", str(stop_reason(r2)))
    back = replayable_blocks(blocks)
    check("回填块剥离本地索引", all("index" not in b and "_json" not in b for b in back), "%d 块" % len(back))

    # chat 流式 tool_calls 聚合
    chat_sse = (
        'data: {"choices":[{"index":0,"delta":{"content":"计算"}}]}\n\n'
        'data: {"choices":[{"index":0,"delta":{"tool_calls":[{"index":0,"id":"call_1",'
        '"function":{"name":"Calculator","arguments":"{\\"expr\\":"}}]}}]}\n\n'
        'data: {"choices":[{"index":0,"delta":{"tool_calls":[{"index":0,'
        '"function":{"arguments":"\\"23*47\\"}"}}]}}]}\n\n'
        'data: {"choices":[{"index":0,"delta":{},"finish_reason":"tool_calls"}],'
        '"usage":{"prompt_tokens":100,"completion_tokens":9,'
        '"prompt_tokens_details":{"cached_tokens":0,"cache_write_tokens":0}}}\n\n'
        "data: [DONE]\n\n"
    )
    r3 = {"api": "chat", "stream": True, "events": parse_sse(chat_sse), "raw": chat_sse,
          "status": 200, "json": None}
    calls = chat_tool_calls(r3)
    check("chat tool_calls 聚合", calls and calls[0]["function"]["name"] == "Calculator",
          calls[0]["function"]["name"] if calls else "无")
    check("chat 参数可解析",
          json.loads(calls[0]["function"]["arguments"]).get("expr") == "23*47" if calls else False,
          calls[0]["function"]["arguments"] if calls else "无")
    u3, _ = usage_of(r3)
    check("chat usage 读/写字段", cache_view(u3)["read"] == 0 and cache_view(u3)["write"] == 0,
          str(cache_view(u3)["read_path"]))
    check("chat stop_reason", stop_reason(r3) == "tool_calls", str(stop_reason(r3)))
    check("chat 正文抽取", text_of(r3) == "计算", repr(text_of(r3)))

    # 判定器
    check("verdict FAIL", verdict_of([chk("a", True), chk("b", False)]) == "FAIL")
    check("verdict WARN", verdict_of([chk("a", True), chk("b", None)]) == "WARN")
    check("verdict PASS", verdict_of([chk("a", True)]) == "PASS")
    check("缺字段判定", find_field({"x": 1}, READ_KEYS) is None)
    check("数字抽取", [int(x) for x in re.findall(r"\d+", "256,179 384")] == [256, 179, 384])
    check("渠道占位后缀", _pin("sk-abc", 467) == "sk-abc-467")
    check("渠道占位幂等", _pin("sk-abc-467", 467) == "sk-abc-467")
    check("JSON 提取", _extract_json('{"marker":"GREEN","count":3}')["count"] == 3)

    print("\n自检结果：%s" % ("全部通过" if ok else "存在失败项，请修复后再联网"))
    return 0 if ok else 1


# ====================================================================== 主流程
RUNNERS = {1: run_item1, 2: run_item2, 3: run_item3, 4: run_item4,
           5: run_item5, 6: run_item6, 7: run_item7, 8: run_item8}


def resolve_key(cli_key):
    if cli_key:
        return cli_key
    for name in KEY_ENV:
        v = os.environ.get(name)
        if v and v.strip():
            return v.strip()
    try:  # Windows 注册表兜底（用户级环境变量）
        import winreg
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, "Environment") as k:
            for name in KEY_ENV:
                try:
                    v, _ = winreg.QueryValueEx(k, name)
                    if v and v.strip():
                        return v.strip()
                except OSError:
                    continue
    except Exception:
        pass
    return None


def _pin(raw, channel):
    """给令牌加渠道号后缀（NewAPI 占位路由）；已带数字后缀的先剥掉，保证幂等。"""
    parts = (raw or "").split("-")
    base = "-".join(parts[:-1]) if len(parts) > 1 and parts[-1].isdigit() else raw
    return "%s-%s" % (base, channel)


def pinned_key_for_channel(channel):
    """按渠道号取值：令牌来自 `.secrets/sites.env` / 环境变量，绝不写进命令行或报告。"""
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    try:
        import site_creds
    except Exception as e:  # pragma: no cover
        raise SystemExit("无法导入 site_creds：%s" % e)
    raw = site_creds.resolve("cn", "token") or site_creds.resolve("cn", "pat")
    if not raw:
        raise SystemExit("未配置站点令牌 PINDU_CN_TOKEN（.secrets/sites.env 或环境变量）")
    return _pin(raw, channel)


def parse_items(s):
    if not s or s.lower() == "all":
        return list(range(1, 9))
    out = []
    for part in re.split(r"[,\s]+", s.strip()):
        if not part:
            continue
        n = int(part)
        if n not in RUNNERS:
            raise SystemExit("--items 只接受 1..8，收到 %s" % part)
        out.append(n)
    return sorted(set(out))


def dry_run(items, client):
    print("预览模式（不发请求）｜网关=%s｜模型=%s" % (client.url, client.model))
    plan = {1: 45, 2: len(LIMIT_MATRIX), 3: 1, 4: 6, 5: 3, 6: 4, 7: 4, 8: 4}
    total = 0
    for n in items:
        total += plan[n]
        print("  第 %d 项 %-28s %s" % (n, ITEM_TITLES[n], ITEM_REQUEST_HINT[n]))
    print("合计约 %d 次请求" % total)
    return 0


def main():
    ap = argparse.ArgumentParser(
        description="宏欧 Kimi K3.1 Pro 接口反馈 8 项复现脚本",
        formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--url", default=DEFAULT_GATEWAY, help="网关根地址，默认 %s" % DEFAULT_GATEWAY)
    ap.add_argument("--model", default=DEFAULT_MODEL, help="模型名，默认 %s" % DEFAULT_MODEL)
    ap.add_argument("--key", default=None, help="不要用：优先读环境变量 SUPPLIER_API_KEY")
    ap.add_argument("--pin-channel", type=int, default=None,
                    help="按渠道号占位路由（取站点令牌构造 sk-xxx-<渠道号>，Key 不进命令行）")
    ap.add_argument("--items", default="all", help="只跑指定项，如 1,4,8；默认全部")
    ap.add_argument("--media-dir", default="inputs/media_k31pro", help="第 7 项素材目录")
    ap.add_argument("--video-a", default="video-sequence-a.mp4")
    ap.add_argument("--video-b", default="video-sequence-b.mp4")
    ap.add_argument("--image", default="image-digits-a.png")
    ap.add_argument("--timeout", type=float, default=300.0)
    ap.add_argument("--insecure", action="store_true", help="关闭 TLS 校验（仅受控环境）")
    ap.add_argument("--out", default=None, help="报告 JSON 路径")
    ap.add_argument("--dry-run", action="store_true", help="只打印计划，不发请求")
    ap.add_argument("--exit-zero", action="store_true",
                    help="无论判定结果都以 0 退出（供任务单验单；结论看报告 JSON）")
    ap.add_argument("--self-test", action="store_true", help="离线自检判定逻辑")
    args = ap.parse_args()

    if args.self_test:
        return self_test()

    items = parse_items(args.items)
    if args.dry_run:
        return dry_run(items, Client(args.url, "dry-run", args.model))

    key = pinned_key_for_channel(args.pin_channel) if args.pin_channel else resolve_key(args.key)
    if not key:
        print("未找到凭据。请设置环境变量 SUPPLIER_API_KEY（或 --pin-channel <渠道号>）。",
              file=sys.stderr)
        return 2

    client = Client(args.url, key, args.model, args.timeout, args.insecure)
    print("宏欧 Kimi K3.1 Pro 反馈复现｜%s｜模型=%s｜项=%s" %
          (datetime.now().strftime("%Y-%m-%dT%H:%M:%S"), client.model, items))
    print("网关=%s" % client.url)

    started = datetime.now()
    all_cases, item_results = [], {}
    for n in items:
        t0 = time.time()
        try:
            cases, res = RUNNERS[n](client, args)
        except Exception as e:  # 单项异常不拖垮整轮
            cases, res = [], {"verdict": "FAIL", "detail": "%s: %s" % (type(e).__name__, e)}
            print("  [FAIL] 第 %d 项执行异常：%s" % (n, res["detail"]))
        res["elapsed_s"] = round(time.time() - t0, 1)
        res["cases"] = len(cases)
        item_results[n] = res
        all_cases.extend(cases)

    # ---- 汇总
    print("\n" + "=" * 78)
    print("汇总")
    counts = {"PASS": 0, "FAIL": 0, "WARN": 0, "SKIP": 0}
    for n in items:
        r = item_results[n]
        v = r.get("verdict", "FAIL")
        counts[v] = counts.get(v, 0) + 1
        detail = r.get("detail") or r.get("failed") or r.get("summary") or ""
        if isinstance(detail, (list, dict)):
            detail = json.dumps(detail, ensure_ascii=False)[:180]
        print("  第 %d 项 %-30s %-4s %5.1fs  %s" %
              (n, ITEM_TITLES[n], v, r.get("elapsed_s", 0), detail))
    print("  用例判定：PASS=%d FAIL=%d WARN=%d SKIP=%d｜请求 %d 次｜耗时 %.1fs" % (
        counts["PASS"], counts["FAIL"], counts["WARN"], counts["SKIP"],
        client.requests, (datetime.now() - started).total_seconds()))

    # ---- 落盘
    out = Path(args.out) if args.out else (
        Path("reports") / datetime.now().strftime("%Y-%m") /
        "supplier_modelsai_kimi-k31pro_feedback.json")
    out.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "meta": {
            "source": "宏欧 Kimi K3.1 Pro 接口测试反馈",
            "gateway": client.url, "model": client.model,
            "items": items, "requests": client.requests,
            "started_at": started.isoformat(timespec="seconds"),
            "finished_at": datetime.now().isoformat(timespec="seconds"),
        },
        "items": {str(n): item_results[n] for n in items},
        "cases": all_cases,
    }
    with open(out, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, indent=2)
    print("  报告 -> %s" % out)

    return 0 if (counts["FAIL"] == 0 or args.exit_zero) else 1


if __name__ == "__main__":
    raise SystemExit(main())
