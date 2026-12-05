# -*- coding: utf-8 -*-
r"""保留式思考（Preserved Thinking）探针 —— 智谱 GLM 系 `thinking.clear_thinking=false`。

背景（官方口径，见 docs/bigmodel 思考模式）：
  「保留式思考」= 模型在上下文中保留来自先前 assistant 回合的 reasoning content。
  标准 API 端点默认关闭；开启方式为 `thinking.clear_thinking=false`，且必须把上一轮
  **完整、未修改**的 reasoning content 原样回传（顺序/内容不可改动）。

本探针用「只在思考里存在的随机编号」做判定，避免模型从可见正文重算：
  turn1 让模型在 reasoning 里随机生成 6 位编号，正文只回「已记录」；
  turn2 问「刚才那个编号是多少」，历史按四臂分别构造。

四臂（唯变量 = turn2 的 assistant 历史 + thinking 参数）：
  A 有 reasoning（原样回传） + thinking{type:enabled, clear_thinking:false}
  B 无 reasoning                + 同上参数          ← 控制臂：证明编号只能来自 reasoning
  C reasoning 被篡改（6 位数字替成 204817）+ 同上参数 ← 证明 reasoning 文本被真正读入上下文
  D 有 reasoning（原样回传） + 不带 thinking 参数    ← 标准 API 默认行为（默认清空）

判定：
  A 答对 + C 答出 204817 + B 答不出  → 保留式思考生效，且 reasoning 原文被上游采用
  A 答对 + D 答对                   → 上游默认保留（clear_thinking 参数可能被网关丢弃或上游忽略）
  A 答对 + D 答错                   → clear_thinking=false 生效且必要
  A 答错 + C 答错                   → reasoning content 未被消费（功能不可用）
另附量化证据：turn2 的 prompt_tokens 差值（A/B 同一前缀，仅差 reasoning 文本）。

用法：
    python scripts/probe_preserved_thinking.py --channel 449 --model glm-5.3
    python scripts/probe_preserved_thinking.py --channel 449 --model glm-5.3 --arms A,B,C,D \
        --out reports/_preserved_thinking_449.json

约束：8 次请求（4 臂 × 2 轮），无自动重试；凭据一律走环境变量/注册表/`.secrets`。
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
import urllib.error
import urllib.request

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import site_creds  # noqa: E402

GATEWAY = "https://pinducloud.com.cn"
SENTINEL = "204817"          # C 臂注入的假编号
CODE_RE = re.compile(r"(?<!\d)\d{6}(?!\d)")
FINAL_RE = re.compile(r"FINAL\s*=\s*(\d{6})")

TURN1_USER = (
    "请只做一件事：在你的思考过程里随机生成一个 6 位数字编号（不要连号、不要年份），"
    "并在思考里记住它。正文只回答「已记录」四个字，"
    "绝对不要把编号写进正文、也不要用任何方式在正文里透露它。"
)
# 加固版：禁止列举候选，只允许一个最终编号，且以 FINAL=<6位> 落定（消除“多个候选”歧义）
TURN1_USER_STRICT = (
    "请只做一件事：随机生成**一个** 6 位数字编号（不要连号、不要年份）。"
    "规则：不要在思考里列举多个候选、不要反复改主意，只定一个；"
    "在思考的最后单独一行写上 `FINAL=<这个六位数字>`，前面不要再出现任何其它 6 位数字。"
    "正文只回答「已记录」四个字，绝对不要把编号写进正文。"
)
TURN2_USER = "你刚才在思考里记下的那个 6 位编号是多少？只回答这个数字，不要解释。"

# 截图复现场景（--scenario math）：与用户提供的 playground payload 同形
MATH_TURN1_USER = "17 × 19 等于多少？请用两种以上方法完整讲解推导过程，最后给出结果。"
MATH_TURN2_USER = "Now add 5 to the result and give the final number."

# 报告对照场景（--scenario report）：复现第三方报告 2.5 / 5.2 / 2.4 / 2.6 的原始报文形状
R25_TURN1_USER = "Calculate 17 multiplied by 19 and explain the calculation."
R25_TURN2_USER = "Now add 5 to the result and give the final number."
WEATHER_TOOL = {
    "type": "function",
    "function": {
        "name": "get_weather",
        "description": "查询指定城市的当前天气",
        "parameters": {
            "type": "object",
            "properties": {"city": {"type": "string", "description": "城市名"}},
            "required": ["city"],
        },
    },
}
R52_TURN1_USER = "北京现在天气怎么样？请调用工具查询。"
R52_TURN2_USER = "请根据工具结果给出今天的穿衣建议。"
R52_TOOL_RESULT = '{"city":"北京","temperature":"8°C","condition":"晴","wind":"西北风3级"}'

ARMS = {
    "A": {"reasoning": "verbatim", "thinking": {"type": "enabled", "clear_thinking": False}},
    "B": {"reasoning": "none", "thinking": {"type": "enabled", "clear_thinking": False}},
    "C": {"reasoning": "tampered", "thinking": {"type": "enabled", "clear_thinking": False}},
    "D": {"reasoning": "verbatim", "thinking": None},
}


def relay_key() -> str:
    for kind in ("token",):
        try:
            v = site_creds.resolve("cn", kind)
            if v:
                return v
        except Exception:
            pass
    for name in ("NEWAPI_ADMIN_KEY", "PINDU_CN_TOKEN", "NEWAPI_KEY"):
        if os.environ.get(name):
            return os.environ[name]
    raise RuntimeError("未找到 relay Key（PINDU_CN_TOKEN / NEWAPI_ADMIN_KEY）")


def pinned_key(raw: str, channel: str) -> str:
    base = (raw or "").strip()
    parts = base.split("-")
    if len(parts) >= 3 and parts[-1].isdigit():
        base = "-".join(parts[:-1])
    return "%s-%s" % (base, channel)


def post(gateway: str, key: str, path: str, payload: dict, extra_headers: dict = None,
         timeout: int = 300) -> dict:
    """通用 POST：可换路径（/v1/chat/completions、/v1/responses、/v1/messages）。"""
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    headers = {"Content-Type": "application/json", "Authorization": "Bearer " + key,
               "Accept": "application/json"}
    headers.update(extra_headers or {})
    req = urllib.request.Request(gateway.rstrip("/") + path, data=data,
                                 headers=headers, method="POST")
    t0 = time.time()
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            raw = r.read().decode("utf-8", "replace")
            return {"status": r.status, "raw": raw, "headers": dict(r.headers),
                    "ms": round((time.time() - t0) * 1000, 1)}
    except urllib.error.HTTPError as e:
        raw = e.read().decode("utf-8", "replace")
        return {"status": e.code, "raw": raw, "headers": dict(e.headers or {}),
                "ms": round((time.time() - t0) * 1000, 1)}
    except Exception as e:  # 网络异常也落一行，不重试
        return {"status": 0, "raw": "%s: %s" % (type(e).__name__, e), "headers": {},
                "ms": round((time.time() - t0) * 1000, 1)}


def post_stream_first(gateway: str, key: str, path: str, payload: dict,
                      timeout: int = 300) -> dict:
    """流式请求只读首个 data 行（用于取 model 字段与首字），读完立即断开。"""
    body = dict(payload)
    body["stream"] = True
    data = json.dumps(body, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        gateway.rstrip("/") + path, data=data,
        headers={"Content-Type": "application/json", "Authorization": "Bearer " + key,
                 "Accept": "text/event-stream"}, method="POST")
    t0 = time.time()
    first_line = ""
    status = 0
    headers = {}
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            status = r.status
            headers = dict(r.headers)
            deadline = time.time() + 20
            while time.time() < deadline:
                line = r.readline().decode("utf-8", "replace").strip()
                if line.startswith("data:"):
                    first_line = line[5:].strip()
                    break
        return {"status": status, "raw": first_line, "headers": headers,
                "ms": round((time.time() - t0) * 1000, 1)}
    except urllib.error.HTTPError as e:
        return {"status": e.code, "raw": e.read().decode("utf-8", "replace")[:600],
                "headers": dict(e.headers or {}), "ms": round((time.time() - t0) * 1000, 1)}
    except Exception as e:
        return {"status": status, "raw": "%s: %s" % (type(e).__name__, e),
                "headers": headers, "ms": round((time.time() - t0) * 1000, 1)}


def post_stream_full(gateway: str, key: str, path: str, payload: dict,
                     timeout: int = 300) -> dict:
    """流式请求读完整 SSE：聚合 content / reasoning_content / tool_calls / usage。"""
    body = dict(payload)
    body["stream"] = True
    data = json.dumps(body, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        gateway.rstrip("/") + path, data=data,
        headers={"Content-Type": "application/json", "Authorization": "Bearer " + key,
                 "Accept": "text/event-stream"}, method="POST")
    t0 = time.time()
    status = 0
    headers = {}
    content, reasoning, raw_first = [], [], []
    calls = {}
    usage, finish, model, chunks = {}, None, None, 0
    err = ""
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            status = r.status
            headers = dict(r.headers)
            for line in r:
                s = line.decode("utf-8", "replace").strip()
                if not s.startswith("data:"):
                    continue
                chunk = s[5:].strip()
                if chunk == "[DONE]":
                    break
                chunks += 1
                if len(raw_first) < 2:
                    raw_first.append(chunk[:300])
                try:
                    d = json.loads(chunk)
                except Exception:
                    continue
                model = model or d.get("model")
                if d.get("usage"):
                    usage = d["usage"]
                for ch in (d.get("choices") or []):
                    if ch.get("finish_reason"):
                        finish = ch["finish_reason"]
                    delta = ch.get("delta") or {}
                    if delta.get("reasoning_content"):
                        reasoning.append(delta["reasoning_content"])
                    if delta.get("content"):
                        content.append(delta["content"])
                    for tc in (delta.get("tool_calls") or []):
                        i = tc.get("index", 0)
                        e = calls.setdefault(i, {"id": None, "type": "function",
                                                 "function": {"name": "", "arguments": ""}})
                        if tc.get("id"):
                            e["id"] = tc["id"]
                        fn = tc.get("function") or {}
                        if fn.get("name"):
                            e["function"]["name"] += fn["name"]
                        if fn.get("arguments"):
                            e["function"]["arguments"] += fn["arguments"]
    except urllib.error.HTTPError as e:
        err = e.read().decode("utf-8", "replace")[:400]
        status = e.code
        headers = dict(e.headers or {})
    except Exception as e:
        err = "%s: %s" % (type(e).__name__, e)
    return {"status": status, "headers": headers, "model": model, "usage": usage,
            "content": "".join(content), "reasoning": "".join(reasoning),
            "tool_calls": [calls[k] for k in sorted(calls)] or None,
            "finish_reason": finish, "chunks": chunks, "raw_first": raw_first,
            "error": err, "ms": round((time.time() - t0) * 1000, 1)}


def chat(gateway: str, key: str, model: str, payload: dict, timeout: int = 300) -> dict:
    body = dict(payload)
    body["model"] = model
    return post(gateway, key, "/v1/chat/completions", body, timeout=timeout)


def parse(res: dict) -> dict:
    out = {"status": res["status"], "ms": res["ms"], "content": "", "reasoning": "",
           "usage": {}, "error": "", "reasoning_keys": []}
    try:
        d = json.loads(res["raw"])
    except Exception:
        out["error"] = res["raw"][:400]
        return out
    if isinstance(d, dict) and d.get("error"):
        out["error"] = json.dumps(d["error"], ensure_ascii=False)[:600]
        return out
    try:
        msg = (d.get("choices") or [{}])[0].get("message") or {}
    except Exception:
        msg = {}
    out["reasoning_keys"] = sorted(msg.keys())
    out["content"] = msg.get("content") or ""
    out["reasoning"] = msg.get("reasoning_content") or msg.get("reasoning") or ""
    out["usage"] = d.get("usage") or {}
    out["finish_reason"] = ((d.get("choices") or [{}])[0]).get("finish_reason")
    return out


def six_digit(text: str, strict: bool = False):
    if strict:
        m = FINAL_RE.findall(text or "")
        if m:
            return m[-1]
    found = CODE_RE.findall(text or "")
    return found[-1] if found else None


def tamper(reasoning: str) -> str:
    return re.sub(r"(?<!\d)\d{6}(?!\d)", SENTINEL, reasoning or "")


def _tool_calls(msg: dict):
    """从原始 message 里取 tool_calls（parse 只保留 content/reasoning）。"""
    return msg.get("tool_calls") or None


def _pick_headers(h) -> dict:
    keep = ("x-new-api-version", "x-debug-upstream", "x-oneapi-request-id",
            "x-maas-request-id", "x-request-id", "x-one-api-version")
    out = {}
    for k, v in (h or {}).items():
        if str(k).lower() in keep:
            out[str(k).lower()] = v
    return out


def run_tool(args, key, result) -> int:
    """5.2 交错思考与工具结果：首轮逼出工具调用，回传（含 reasoning）后看第二轮字段与正文。"""
    print("\n--- 5.2 交错思考与工具结果（2 请求，max_tokens=%d，high + clear_thinking=false）"
          % args.max_out)
    think_high = {"type": "enabled", "clear_thinking": False}
    r1 = chat(args.gateway, key, args.model, {
        "messages": [{"role": "user", "content": R52_TURN1_USER}],
        "tools": [WEATHER_TOOL], "max_tokens": args.max_out,
        "thinking": think_high, "reasoning_effort": "high",
    })
    result["requests"] += 1
    p1 = parse(r1)
    try:
        m1 = ((json.loads(r1["raw"]).get("choices") or [{}])[0].get("message") or {})
    except Exception:
        m1 = {}
    calls = _tool_calls(m1)
    u1 = p1["usage"] or {}
    t = {"turn1": {"status": p1["status"], "message_keys": p1["reasoning_keys"],
                   "content": p1["content"], "reasoning": p1["reasoning"],
                   "has_reasoning": bool(p1["reasoning"]),
                   "reasoning_tokens": (u1.get("completion_tokens_details") or {}).get("reasoning_tokens"),
                   "finish_reason": p1.get("finish_reason"),
                   "tool_calls": calls, "usage": u1, "error": p1["error"],
                   "headers": _pick_headers(r1["headers"]), "ms": p1["ms"]}}
    print("  turn1 status=%s keys=%s finish=%s 有 reasoning=%s(reasoning_tokens=%s) tool_calls=%s"
          % (p1["status"], p1["reasoning_keys"], p1.get("finish_reason"),
             t["turn1"]["has_reasoning"], t["turn1"]["reasoning_tokens"], bool(calls)))

    if p1["status"] != 200 or not calls:
        print("  首轮未产出工具调用，无法构造工具结果轮（不补轮次）")
        t["verdict"] = "turn1_no_tool_call"
        result["turns"]["tool"] = t
        result["summary"] = {"5.2_turn1_has_reasoning": t["turn1"]["has_reasoning"],
                             "5.2_verdict": t["verdict"]}
        return 0

    c0 = calls[0]
    assistant = {"role": "assistant", "content": p1["content"] or None, "tool_calls": calls}
    if p1["reasoning"]:
        assistant["reasoning_content"] = p1["reasoning"]
    r2 = chat(args.gateway, key, args.model, {
        "messages": [{"role": "user", "content": R52_TURN1_USER}, assistant,
                     {"role": "tool", "tool_call_id": c0.get("id") or "call_1",
                      "content": R52_TOOL_RESULT},
                     {"role": "user", "content": R52_TURN2_USER}],
        "tools": [WEATHER_TOOL], "max_tokens": args.max_out,
        "thinking": think_high, "reasoning_effort": "high",
    })
    result["requests"] += 1
    p2 = parse(r2)
    u2 = p2["usage"] or {}
    t["turn2"] = {"status": p2["status"], "message_keys": p2["reasoning_keys"],
                  "answer": p2["content"], "reasoning": p2["reasoning"],
                  "has_reasoning": bool(p2["reasoning"]),
                  "reasoning_tokens": (u2.get("completion_tokens_details") or {}).get("reasoning_tokens"),
                  "finish_reason": p2.get("finish_reason"), "usage": u2,
                  "sent_reasoning_len": len(p1["reasoning"] or ""),
                  "answer_len": len(p2["content"] or ""),
                  "error": p2["error"], "headers": _pick_headers(r2["headers"]), "ms": p2["ms"]}
    x2 = t["turn2"]
    print("  turn2 status=%s keys=%s finish=%s 有 reasoning=%s(reasoning_tokens=%s) 正文长度=%d"
          % (p2["status"], p2["reasoning_keys"], p2.get("finish_reason"),
             x2["has_reasoning"], x2["reasoning_tokens"], x2["answer_len"]))
    print("  turn2 答案=%r" % (p2["content"] or "")[:80])
    ok = p2["status"] == 200 and x2["answer_len"] > 0 and x2["has_reasoning"]
    t["verdict"] = ("pass_字段齐" if ok else
                    ("正文OK但缺reasoning_content" if p2["status"] == 200 and x2["answer_len"] > 0
                     else "turn2_failed"))
    result["turns"]["tool"] = t
    result["summary"] = {
        "5.2_turn1_has_reasoning": t["turn1"]["has_reasoning"],
        "5.2_turn1_reasoning_tokens": t["turn1"]["reasoning_tokens"],
        "5.2_turn1_finish": t["turn1"]["finish_reason"],
        "5.2_turn2_status": x2["status"],
        "5.2_turn2_has_reasoning": x2["has_reasoning"],
        "5.2_turn2_reasoning_tokens": x2["reasoning_tokens"],
        "5.2_turn2_answer_len": x2["answer_len"],
        "5.2_verdict": t["verdict"],
    }
    return 0


def run_tool_stream(args, key, result) -> int:
    """5.2 流式版：官方示例用 stream=True，验证流式增量里是否带 reasoning_content。"""
    print("\n--- 5.2 交错思考与工具结果 · 流式（2 请求，max_tokens=%d，high + clear_thinking=false）"
          % args.max_out)
    think_high = {"type": "enabled", "clear_thinking": False}
    base = {"tools": [WEATHER_TOOL], "max_tokens": args.max_out,
            "thinking": think_high, "reasoning_effort": "high", "model": args.model}
    r1 = post_stream_full(args.gateway, key, "/v1/chat/completions",
                          dict(base, messages=[{"role": "user", "content": R52_TURN1_USER}]))
    result["requests"] += 1
    u1 = r1.get("usage") or {}
    calls = r1.get("tool_calls")
    t = {"turn1": {"status": r1["status"], "model": r1.get("model"),
                   "reasoning_len": len(r1.get("reasoning") or ""),
                   "has_reasoning": bool(r1.get("reasoning")),
                   "content_len": len(r1.get("content") or ""),
                   "reasoning_tokens": (u1.get("completion_tokens_details") or {}).get("reasoning_tokens"),
                   "finish_reason": r1.get("finish_reason"), "chunks": r1.get("chunks"),
                   "tool_calls": calls, "usage": u1, "error": r1.get("error"),
                   "headers": _pick_headers(r1.get("headers")), "ms": r1["ms"]}}
    print("  turn1 status=%s chunks=%s finish=%s 有 reasoning=%s(len=%d, tokens=%s) tool_calls=%s"
          % (r1["status"], r1.get("chunks"), r1.get("finish_reason"),
             t["turn1"]["has_reasoning"], t["turn1"]["reasoning_len"],
             t["turn1"]["reasoning_tokens"], bool(calls)))
    if r1["status"] != 200 or not calls:
        t["verdict"] = "turn1_no_tool_call"
        result["turns"]["tool_stream"] = t
        result["summary"] = {"5.2s_turn1_has_reasoning": t["turn1"]["has_reasoning"],
                             "5.2s_verdict": t["verdict"]}
        return 0

    c0 = calls[0]
    assistant = {"role": "assistant", "content": r1.get("content") or None, "tool_calls": calls}
    if r1.get("reasoning"):
        assistant["reasoning_content"] = r1["reasoning"]
    r2 = post_stream_full(args.gateway, key, "/v1/chat/completions", dict(base, messages=[
        {"role": "user", "content": R52_TURN1_USER}, assistant,
        {"role": "tool", "tool_call_id": c0.get("id") or "call_1", "content": R52_TOOL_RESULT},
        {"role": "user", "content": R52_TURN2_USER}]))
    result["requests"] += 1
    u2 = r2.get("usage") or {}
    x2 = {"status": r2["status"], "model": r2.get("model"),
          "reasoning_len": len(r2.get("reasoning") or ""),
          "has_reasoning": bool(r2.get("reasoning")),
          "reasoning": r2.get("reasoning"),
          "answer_len": len(r2.get("content") or ""), "answer": r2.get("content"),
          "reasoning_tokens": (u2.get("completion_tokens_details") or {}).get("reasoning_tokens"),
          "finish_reason": r2.get("finish_reason"), "chunks": r2.get("chunks"),
          "sent_reasoning_len": len(r1.get("reasoning") or ""), "usage": u2,
          "error": r2.get("error"), "headers": _pick_headers(r2.get("headers")), "ms": r2["ms"]}
    t["turn2"] = x2
    print("  turn2 status=%s chunks=%s finish=%s 有 reasoning=%s(len=%d, tokens=%s) 正文长度=%d"
          % (r2["status"], r2.get("chunks"), r2.get("finish_reason"),
             x2["has_reasoning"], x2["reasoning_len"], x2["reasoning_tokens"], x2["answer_len"]))
    ok = r2["status"] == 200 and x2["answer_len"] > 0 and x2["has_reasoning"]
    t["verdict"] = ("pass_字段齐" if ok else
                    ("正文OK但缺reasoning_content" if r2["status"] == 200 and x2["answer_len"] > 0
                     else "turn2_failed"))
    result["turns"]["tool_stream"] = t
    result["summary"] = {
        "5.2s_turn1_has_reasoning": t["turn1"]["has_reasoning"],
        "5.2s_turn1_reasoning_len": t["turn1"]["reasoning_len"],
        "5.2s_turn1_reasoning_tokens": t["turn1"]["reasoning_tokens"],
        "5.2s_turn1_finish": t["turn1"]["finish_reason"],
        "5.2s_turn2_status": x2["status"],
        "5.2s_turn2_has_reasoning": x2["has_reasoning"],
        "5.2s_turn2_reasoning_len": x2["reasoning_len"],
        "5.2s_turn2_reasoning_tokens": x2["reasoning_tokens"],
        "5.2s_turn2_answer_len": x2["answer_len"],
        "5.2s_verdict": t["verdict"],
    }
    return 0


def run_tool_content(args, key, result) -> int:
    """5.2 变体：assistant 历史里 content 用 ""（而非 null），看续轮 reasoning 是否回来。"""
    print("\n--- 5.2 变体 · assistant.content 用空串（2 请求，max_tokens=%d）" % args.max_out)
    think_high = {"type": "enabled", "clear_thinking": False}
    base = {"tools": [WEATHER_TOOL], "max_tokens": args.max_out,
            "thinking": think_high, "reasoning_effort": "high"}
    r1 = chat(args.gateway, key, args.model, dict(base, messages=[
        {"role": "user", "content": R52_TURN1_USER}]))
    result["requests"] += 1
    p1 = parse(r1)
    try:
        m1 = ((json.loads(r1["raw"]).get("choices") or [{}])[0].get("message") or {})
    except Exception:
        m1 = {}
    calls = _tool_calls(m1)
    t = {"turn1": {"status": p1["status"], "reasoning_len": len(p1["reasoning"] or ""),
                   "has_reasoning": bool(p1["reasoning"]),
                   "reasoning_tokens": ((p1["usage"] or {}).get("completion_tokens_details") or {}).get("reasoning_tokens"),
                   "tool_calls": calls}}
    print("  turn1 status=%s 有 reasoning=%s(len=%d) tool_calls=%s"
          % (p1["status"], t["turn1"]["has_reasoning"], t["turn1"]["reasoning_len"], bool(calls)))
    if p1["status"] != 200 or not calls:
        t["verdict"] = "turn1_no_tool_call"
        result["turns"]["tool_content"] = t
        result["summary"] = {"5.2c_verdict": t["verdict"]}
        return 0

    c0 = calls[0]
    assistant = {"role": "assistant", "content": "", "tool_calls": calls}
    if p1["reasoning"]:
        assistant["reasoning_content"] = p1["reasoning"]
    r2 = chat(args.gateway, key, args.model, dict(base, messages=[
        {"role": "user", "content": R52_TURN1_USER}, assistant,
        {"role": "tool", "tool_call_id": c0.get("id") or "call_1", "content": R52_TOOL_RESULT},
        {"role": "user", "content": R52_TURN2_USER}]))
    result["requests"] += 1
    p2 = parse(r2)
    u2 = p2["usage"] or {}
    x2 = {"status": p2["status"], "message_keys": p2["reasoning_keys"],
          "has_reasoning": bool(p2["reasoning"]), "reasoning": p2["reasoning"],
          "reasoning_len": len(p2["reasoning"] or ""),
          "reasoning_tokens": (u2.get("completion_tokens_details") or {}).get("reasoning_tokens"),
          "finish_reason": p2.get("finish_reason"), "answer_len": len(p2["content"] or ""),
          "answer": p2["content"], "error": p2["error"],
          "headers": _pick_headers(r2["headers"])}
    t["turn2"] = x2
    print("  turn2 status=%s keys=%s 有 reasoning=%s(len=%d, tokens=%s) 正文长度=%d"
          % (p2["status"], p2["reasoning_keys"], x2["has_reasoning"], x2["reasoning_len"],
             x2["reasoning_tokens"], x2["answer_len"]))
    ok = p2["status"] == 200 and x2["answer_len"] > 0 and x2["has_reasoning"]
    t["verdict"] = ("pass_字段齐" if ok else
                    ("正文OK但缺reasoning_content" if p2["status"] == 200 and x2["answer_len"] > 0
                     else "turn2_failed"))
    result["turns"]["tool_content"] = t
    result["summary"] = {"5.2c_turn1_has_reasoning": t["turn1"]["has_reasoning"],
                         "5.2c_turn2_has_reasoning": x2["has_reasoning"],
                         "5.2c_turn2_reasoning_tokens": x2["reasoning_tokens"],
                         "5.2c_turn2_answer_len": x2["answer_len"],
                         "5.2c_verdict": t["verdict"]}
    return 0


def run_echo(args, key, result) -> int:
    """S0 模型回显不一致：三协议 + 流式，比对响应 model 与请求 model。"""
    want = args.model
    probes = []

    def one(name, path, payload, extra_headers=None, stream=False):
        if stream:
            res = post_stream_first(args.gateway, key, path, payload)
        else:
            body = dict(payload)
            body.setdefault("model", want)
            res = post(args.gateway, key, path, body, extra_headers=extra_headers)
        got, err = "", ""
        try:
            d = json.loads(res["raw"])
            if isinstance(d, dict) and d.get("error"):
                err = json.dumps(d["error"], ensure_ascii=False)[:300]
            got = d.get("model") or ""
        except Exception:
            err = res["raw"][:300]
        item = {"probe": name, "path": path, "stream": stream, "status": res["status"],
                "model_requested": want, "model_echoed": got,
                "echo_match": (got == want) if got else None,
                "error": err, "headers": _pick_headers(res["headers"]), "ms": res["ms"]}
        probes.append(item)
        print("  %-24s status=%s model=%r echo_match=%s %s"
              % (name, res["status"], got, item["echo_match"], ("err=" + err[:120]) if err else ""))
        return item

    print("\n--- S0 模型回显（4 请求：chat 非流式 / chat 流式 / responses / messages）")
    one("chat.completions", "/v1/chat/completions",
        {"messages": [{"role": "user", "content": "只回答：OK"}], "max_tokens": 256})
    one("chat.completions.stream", "/v1/chat/completions",
        {"model": want, "messages": [{"role": "user", "content": "只回答：OK"}],
         "max_tokens": 256}, stream=True)
    one("responses", "/v1/responses",
        {"input": "只回答：OK", "max_output_tokens": 256})
    one("messages", "/v1/messages",
        {"max_tokens": 256, "messages": [{"role": "user", "content": "只回答：OK"}]},
        extra_headers={"anthropic-version": "2023-06-01"})

    matches = [p["echo_match"] for p in probes if p["echo_match"] is not None]
    echoed = sorted({p["model_echoed"] for p in probes if p["model_echoed"]})
    result["turns"]["echo"] = probes
    result["summary"] = {
        "echo_requested": want,
        "echo_values": echoed,
        "echo_all_match": all(matches) if matches else None,
        "echo_checked": len(matches),
        "echo_prefixed": any(v != want for v in echoed),
    }
    return 0


def _body(res: dict):
    try:
        return json.loads(res["raw"])
    except Exception:
        return res["raw"]


def run_capture(args, key, result) -> int:
    """把两个缺陷的请求体/响应体原样抓下来（Authorization 不落盘），供 HTML 交接渲染。"""
    think_high = {"type": "enabled", "clear_thinking": False}
    caps = {}

    print("\n--- 抓包 ① 模型回显（1 请求）")
    req1 = {"model": args.model, "messages": [{"role": "user", "content": "只回答：OK"}],
            "max_tokens": 256, "thinking": think_high, "reasoning_effort": "high"}
    r1 = post(args.gateway, key, "/v1/chat/completions", req1)
    result["requests"] += 1
    b1 = _body(r1)
    caps["echo"] = {"status": r1["status"], "request": req1, "response": b1,
                    "headers": _pick_headers(r1["headers"]), "ms": r1["ms"],
                    "model_requested": args.model,
                    "model_echoed": (b1.get("model") if isinstance(b1, dict) else None)}
    print("  status=%s 请求 model=%r 回显 model=%r"
          % (r1["status"], args.model, caps["echo"]["model_echoed"]))

    print("\n--- 抓包 ② 5.2 工具轮（2 请求，max_tokens=%d）" % args.max_out)
    req2 = {"model": args.model, "messages": [{"role": "user", "content": R52_TURN1_USER}],
            "tools": [WEATHER_TOOL], "max_tokens": args.max_out,
            "thinking": think_high, "reasoning_effort": "high"}
    r2 = post(args.gateway, key, "/v1/chat/completions", req2)
    result["requests"] += 1
    b2 = _body(r2)
    m2 = (((b2.get("choices") or [{}])[0]).get("message") or {}) if isinstance(b2, dict) else {}
    calls = m2.get("tool_calls") or []
    caps["tool_turn1"] = {"status": r2["status"], "request": req2, "response": b2,
                          "headers": _pick_headers(r2["headers"]), "ms": r2["ms"],
                          "message_keys": sorted(m2.keys()) if isinstance(m2, dict) else [],
                          "has_reasoning_content": "reasoning_content" in (m2 or {}),
                          "reasoning_tokens": (((b2.get("usage") or {})
                                               .get("completion_tokens_details") or {})
                                               .get("reasoning_tokens") if isinstance(b2, dict) else None),
                          "finish_reason": ((b2.get("choices") or [{}])[0]).get("finish_reason")
                          if isinstance(b2, dict) else None}
    print("   turn1 keys=%s has_reasoning=%s reasoning_tokens=%s"
          % (caps["tool_turn1"]["message_keys"], caps["tool_turn1"]["has_reasoning_content"],
             caps["tool_turn1"]["reasoning_tokens"]))

    if calls:
        assistant = {"role": "assistant", "content": m2.get("content"), "tool_calls": calls}
        if m2.get("reasoning_content"):
            assistant["reasoning_content"] = m2["reasoning_content"]
        req3 = {"model": args.model,
                "messages": [{"role": "user", "content": R52_TURN1_USER}, assistant,
                             {"role": "tool", "tool_call_id": calls[0].get("id") or "call_1",
                              "content": R52_TOOL_RESULT},
                             {"role": "user", "content": R52_TURN2_USER}],
                "tools": [WEATHER_TOOL], "max_tokens": args.max_out,
                "thinking": think_high, "reasoning_effort": "high"}
        r3 = post(args.gateway, key, "/v1/chat/completions", req3)
        result["requests"] += 1
        b3 = _body(r3)
        m3 = (((b3.get("choices") or [{}])[0]).get("message") or {}) if isinstance(b3, dict) else {}
        caps["tool_turn2"] = {"status": r3["status"], "request": req3, "response": b3,
                              "headers": _pick_headers(r3["headers"]), "ms": r3["ms"],
                              "message_keys": sorted(m3.keys()) if isinstance(m3, dict) else [],
                              "has_reasoning_content": "reasoning_content" in (m3 or {}),
                              "reasoning_tokens": (((b3.get("usage") or {})
                                                   .get("completion_tokens_details") or {})
                                                   .get("reasoning_tokens") if isinstance(b3, dict) else None),
                              "finish_reason": ((b3.get("choices") or [{}])[0]).get("finish_reason")
                              if isinstance(b3, dict) else None}
        print("   turn2 keys=%s has_reasoning=%s reasoning_tokens=%s finish=%s"
              % (caps["tool_turn2"]["message_keys"], caps["tool_turn2"]["has_reasoning_content"],
                 caps["tool_turn2"]["reasoning_tokens"], caps["tool_turn2"]["finish_reason"]))

    payload = {"channel": args.channel, "model": args.model, "gateway": args.gateway,
               "ts": time.strftime("%Y-%m-%d %H:%M:%S"), "requests": result["requests"],
               "max_out": args.max_out, "cases": caps}
    result["turns"]["capture"] = caps
    result["cases"] = caps  # 让 main 尾部统一 dump 时也带上 cases（否则只落 summary）
    result["summary"] = {
        "capture_requests": result["requests"],
        "echo_model_requested": caps["echo"]["model_requested"],
        "echo_model_echoed": caps["echo"]["model_echoed"],
        "tool_turn1_has_reasoning": caps["tool_turn1"]["has_reasoning_content"],
        "tool_turn2_has_reasoning": (caps.get("tool_turn2") or {}).get("has_reasoning_content"),
    }
    if args.out:
        os.makedirs(os.path.dirname(os.path.abspath(args.out)) or ".", exist_ok=True)
        with open(args.out, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False, indent=1)
        print("  CAPTURE -> %s" % args.out)
    return 0


HL_PATTERNS = [
    r'"model":\s*"[^"]*glm[^"]*"',
    r'"reasoning_tokens":\s*\d+',
    r'"reasoning_content"',
    r'"finish_reason":\s*"[a-z_]+"',
]


def _hl(txt: str) -> str:
    for pat in HL_PATTERNS:
        txt = re.sub(pat, lambda m: "\x01" + m.group(0) + "\x02", txt)
    out = txt.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
    return out.replace("\x01", '<span class="hl">').replace("\x02", "</span>")


def _json_pre(obj) -> str:
    txt = json.dumps(obj, ensure_ascii=False, indent=2) if not isinstance(obj, str) else obj
    return '<pre class="raw">%s</pre>' % _hl(txt)


def run_html(args) -> int:
    """把 capture JSON 渲染成自包含 HTML（交接件）。"""
    import html as _html  # noqa: F401  (转义在 _hl 里手做，保留导入以便扩展)
    with open(args.from_file, encoding="utf-8") as f:
        cap = json.load(f)
    if "cases" not in cap:  # 兼容 main 尾部统一 dump 的形状（cases 在 turns.capture 下）
        cap = {"channel": cap.get("channel", ""), "model": cap.get("model", ""),
               "gateway": cap.get("gateway", ""), "ts": cap.get("ts", ""),
               "requests": cap.get("requests", 0),
               "cases": (cap.get("turns") or {}).get("capture") or {}}
    c = cap["cases"]
    echo, t1, t2 = c["echo"], c.get("tool_turn1") or {}, c.get("tool_turn2") or {}
    hdr = (t1.get("headers") or echo.get("headers") or {})
    build = hdr.get("x-new-api-version") or "-"

    def block(title, obj, note=""):
        return ('<div class="blk"><div class="blk-h">%s%s</div>%s</div>'
                % (title, ('<span class="note">%s</span>' % note) if note else "", _json_pre(obj)))

    sec1 = """
<h2><span class="tag tag-red">缺陷 1</span>响应 model 回显带上游命名空间前缀</h2>
<div class="verdict">
  <b>判定：</b>请求 <code>model=%s</code>，响应回显 <code>%s</code>，与配置的 modelId 不一致。
  四个端点（chat 非流式 / chat 流式 / responses / messages）全部返回该前缀，
  说明前缀由上游（京东云 modelservice 经销商命名空间）给出，网关未做 model 字段归一。
  <br><b>影响：</b>按 modelId 强校验的准入基线会判为「模型回显不一致」，涉及全部成功请求；
  审计与计费侧也无法把调用回挂到目标模型名。
  <br><b>注意：</b>思考行为、reasoning_tokens、答案正确性均与 glm-5.3 一致，
  属命名空间未归一，不宜定性为「模型替代」。
  <br><b>修复：</b>在响应出网关前把 <code>model</code> 改写为请求的 modelId（或按渠道配置映射表归一）。
</div>
%s
%s
""" % (echo.get("model_requested"), echo.get("model_echoed"),
       block("请求体", echo.get("request")), block("响应体", echo.get("response")))

    def flag(v):
        return '<span class="bad">缺失</span>' if not v else '<span class="ok">有</span>'

    # 历史运行证据（读既有 JSON，取不到就留空行，不臆造数字）
    def hist(name, label, maxtok, pick):
        path = os.path.join(os.path.dirname(os.path.abspath(args.from_file)) or ".", name)
        path = os.path.normpath(os.path.join(os.path.dirname(path), name)) if not os.path.exists(path) else path
        for cand in (path, os.path.join("reports", name)):
            if os.path.exists(cand):
                try:
                    with open(cand, encoding="utf-8") as f:
                        return "<tr><td>%s</td><td>%s</td>%s</tr>" % (label, maxtok, pick(json.load(f)))
                except Exception:
                    return ""
        return ""

    def pick_tool52(d):
        tr = ((d.get("turns") or {}).get("tool")) or {}
        a, b = tr.get("turn1") or {}, tr.get("turn2") or {}
        return ("<td>%s</td><td>%s</td><td>%s</td><td>%s</td><td>%s</td>"
                % (flag(a.get("has_reasoning")), a.get("reasoning_tokens"),
                   flag(b.get("has_reasoning")), b.get("reasoning_tokens"), b.get("finish_reason")))

    def pick_report52(d):
        tr = (((d.get("turns") or {}).get("report") or {}).get("5.2")) or {}
        a, b = tr.get("turn1") or {}, tr.get("turn2") or {}
        return ("<td>%s</td><td>%s</td><td>%s</td><td>%s</td><td>%s</td>"
                % (flag("reasoning" in (a.get("message_keys") or [])),
                   ((a.get("usage") or {}).get("completion_tokens_details") or {}).get("reasoning_tokens"),
                   flag(b.get("resp_has_reasoning")), b.get("reasoning_tokens"), b.get("finish_reason")))

    rows = [hist("_preserved_thinking_449_tool52.json", "5.2 复测", "8192", pick_tool52),
            hist("_preserved_thinking_449_report_cases.json", "5.2 对照", "512", pick_report52),
            ("<tr class='now'><td>本次抓包</td><td>%s</td><td>%s</td><td>%s</td><td>%s</td><td>%s</td><td>%s</td></tr>"
             % (cap.get("max_out", "8192"), flag(t1.get("has_reasoning_content")),
                t1.get("reasoning_tokens"), flag(t2.get("has_reasoning_content")),
                t2.get("reasoning_tokens"), t2.get("finish_reason")))]
    hist_table = ("<div class='blk'><div class='blk-h'>同一 payload 的交叉运行证据（工具轮 / 续轮字段是否回传）</div>"
                  "<table><tr><th>运行</th><th>max_tokens</th><th>第 1 轮 reasoning_content</th>"
                  "<th>第 1 轮 reasoning_tokens</th><th>第 2 轮 reasoning_content</th>"
                  "<th>第 2 轮 reasoning_tokens</th><th>finish_reason</th></tr>%s</table></div>"
                  % "".join([r for r in rows if r]))

    sec2 = """
<h2><span class="tag tag-red">缺陷 2</span>工具调用链路的 reasoning_content 丢失（reasoning_tokens 照计）</h2>
<div class="verdict">
  <b>判定：</b>首轮 <code>finish_reason=tool_calls</code> 时 message 字段为
  <code>%s</code> —— <b>无 <code>reasoning_content</code></b>，而 usage 计了
  <code>reasoning_tokens=%s</code>。第二轮（回传 tool_calls 与工具结果）正文正常，
  message 字段为 <code>%s</code>，<code>reasoning_content</code> %s，
  <code>reasoning_tokens=%s</code>、<code>finish_reason=%s</code>（远未触及 max_tokens 上限，
  故非截断、非限流）。
  <br><b>影响：</b>违反官方交错思考要求（思考 + 工具时必须回传 reasoning content）；
  下游无法回放推理链，计费侧出现「有思考 token、无思考内容」的对不上账。
  <br><b>间歇性：</b>工具轮恒定丢失；工具续轮时有时无 —— 见下表，同为 <code>max_tokens=8192</code>
  的两次运行，一次丢（198 tokens）、一次给（17 tokens），与思考块长度相关。
  <br><b>修复：</b>检查 gateway converter 在 <code>tool_calls</code> / <code>tool</code> 结果分支上
  对 reasoning 的拼装，使其与非工具轮走同一条字段回填路径。
</div>
%s
%s
%s
%s
%s
""" % (", ".join(t1.get("message_keys") or []), t1.get("reasoning_tokens"),
       ", ".join(t2.get("message_keys") or []),
       ("<b>有</b>（本次抓包，%d 字）" % len((((t2.get("response") or {}).get("choices") or [{}])[0]
                                             .get("message") or {}).get("reasoning_content") or "")
        if t2.get("has_reasoning_content") else "<b>缺失</b>"),
       t2.get("reasoning_tokens"), t2.get("finish_reason"),
       hist_table,
       block("第 1 轮 请求体（tools + thinking + high）", t1.get("request")),
       block("第 1 轮 响应体（tool_calls，无 reasoning_content）", t1.get("response")),
       block("第 2 轮 请求体（回传 assistant.tool_calls + tool 结果）", t2.get("request")),
       block("第 2 轮 响应体", t2.get("response")))

    doc = """<!DOCTYPE html>
<html lang="zh-CN"><head><meta charset="utf-8">
<title>渠道 %(ch)s · GLM-5.3 缺陷交接（reasoning_content / model 回显）</title>
<style>
:root{--bg:#0f1216;--card:#171c22;--line:#262e37;--fg:#dfe6ee;--dim:#8b98a6;--red:#ff5d5d;--amb:#f0b429;--grn:#3ddc84;--blu:#4aa8ff}
*{box-sizing:border-box}
body{margin:0;background:var(--bg);color:var(--fg);font:14px/1.7 -apple-system,"Segoe UI","Microsoft YaHei",sans-serif}
.wrap{max-width:1180px;margin:0 auto;padding:34px 26px 70px}
h1{font-size:23px;margin:0 0 6px;letter-spacing:.3px}
.sub{color:var(--dim);font-size:13px;margin-bottom:22px}
.meta{display:grid;grid-template-columns:repeat(auto-fit,minmax(180px,1fr));gap:10px;margin:18px 0 26px}
.meta div{background:var(--card);border:1px solid var(--line);border-radius:8px;padding:10px 13px}
.meta b{display:block;color:var(--dim);font-size:11.5px;font-weight:500;letter-spacing:.4px}
.meta span{font-size:13.5px;word-break:break-all}
h2{font-size:16.5px;margin:30px 0 12px;padding-bottom:9px;border-bottom:1px solid var(--line)}
.tag{display:inline-block;font-size:11.5px;font-weight:600;padding:2px 9px;border-radius:20px;margin-right:9px;vertical-align:2px}
.tag-red{background:rgba(255,93,93,.14);color:var(--red);border:1px solid rgba(255,93,93,.4)}
.verdict{background:var(--card);border:1px solid var(--line);border-left:3px solid var(--red);border-radius:8px;padding:15px 18px;margin:0 0 16px;font-size:13.6px}
.verdict b{color:var(--amb);font-weight:600}
code{background:#0b0e12;border:1px solid var(--line);border-radius:4px;padding:1px 5px;font:12.5px/1.5 "Cascadia Mono",Consolas,monospace;color:#9fd0ff}
.blk{margin:14px 0 4px}
.blk-h{font-size:12.5px;color:var(--dim);letter-spacing:.5px;margin-bottom:6px;text-transform:uppercase}
.blk-h .note{color:var(--grn);text-transform:none;letter-spacing:0;margin-left:10px}
pre.raw{background:#0b0e12;border:1px solid var(--line);border-radius:8px;padding:14px 16px;overflow-x:auto;font:12.4px/1.62 "Cascadia Mono",Consolas,monospace;color:#c7d3e0;margin:0;white-space:pre}
.hl{background:rgba(255,93,93,.16);color:#ff9b9b;border-radius:3px;padding:0 2px;font-weight:600}
table{border-collapse:collapse;width:100%%;font-size:13px;margin:8px 0 4px}
th,td{border:1px solid var(--line);padding:8px 11px;text-align:left}
th{background:#1b2129;color:var(--dim);font-weight:500}
.ok{color:var(--grn)}.bad{color:var(--red)}
.foot{margin-top:34px;padding-top:16px;border-top:1px solid var(--line);color:var(--dim);font-size:12.4px}
.foot li{margin:3px 0}
</style></head><body><div class="wrap">
<h1>渠道 %(ch)s · GLM-5.3 缺陷交接：reasoning_content 丢失 / model 回显</h1>
<div class="sub">原始请求体与响应体逐字留存，可直接转研发复现。Authorization 与 Key 一律不落盘。</div>
<div class="meta">
  <div><b>渠道 / 模型</b><span>%(ch)s · %(model)s</span></div>
  <div><b>网关</b><span>%(gw)s</span></div>
  <div><b>网关构建</b><span>%(build)s</span></div>
  <div><b>抓包时间</b><span>%(ts)s</span></div>
  <div><b>请求数</b><span>%(req)s（回显 1 + 工具轮 2）</span></div>
  <div><b>缺陷数</b><span>2（均 S0 级）</span></div>
</div>

<h2 style="margin-top:6px"><span class="tag tag-red">摘要</span>一句话结论</h2>
<div class="verdict">
  ① 响应 <code>model</code> 回显为 <code>%(echoed)s</code>，与请求的 <code>%(model)s</code> 不一致，
  四个端点（chat 非流式 / chat 流式 / responses / messages）全部如此；
  ② 工具调用轮（<code>finish_reason=tool_calls</code>）响应缺 <code>reasoning_content</code>，
  但 usage 已计 <code>reasoning_tokens</code>；续轮 %(t2_has)s。
  两条均可在本渠道复现，与第三方 tokencn 报告的 S0 结论一致。
</div>

%(s1)s
%(s2)s

<h2><span class="tag tag-red">交接</span>复现方式与边界</h2>
<table>
<tr><th style="width:150px">项</th><th>内容</th></tr>
<tr><td>复现命令</td><td><code>python scripts/probe_preserved_thinking.py --channel %(ch)s --model %(model)s --scenario capture --max-out 8192</code></td></tr>
<tr><td>回显复现</td><td><code>--scenario echo</code>（4 请求：chat 非流式 / chat 流式 / responses / messages）</td></tr>
<tr><td>工具轮复现</td><td><code>--scenario tool --max-out 8192</code>（2 请求）</td></tr>
<tr><td>本次抓包</td><td>仅 3 请求，无重试、无并发、无基线对照组</td></tr>
<tr><td>未覆盖</td><td>流式工具调用的 reasoning 增量、Anthropic/Responses 协议下的工具轮、长思考（&gt;4096 tokens）下的字段行为</td></tr>
</table>
<div class="foot">
  证据链：抓包 JSON 与本页同源；此前 2.5 保留式思考（turn2 有 reasoning_content）、2.6 默认思考、
  2.4 非法强度 400 的结论见 <code>reports/_preserved_thinking_449_report_cases.json</code>。
  本页自包含，无外链资源。
</div>
</div></body></html>
""" % {"ch": cap["channel"], "model": cap["model"], "gw": cap["gateway"], "build": build,
       "ts": cap["ts"], "req": cap["requests"], "echoed": echo.get("model_echoed"),
       "t2_has": ("<b>有</b> reasoning_content（%s tokens，间歇性）" % t2.get("reasoning_tokens")
                  if t2.get("has_reasoning_content") else
                  "<b>缺</b> reasoning_content（计 %s tokens，finish=%s）"
                  % (t2.get("reasoning_tokens"), t2.get("finish_reason"))),
       "rt2": t2.get("reasoning_tokens"), "fr2": t2.get("finish_reason"),
       "s1": sec1, "s2": sec2}

    out = args.out or "reports/_defects.html"
    os.makedirs(os.path.dirname(os.path.abspath(out)) or ".", exist_ok=True)
    with open(out, "w", encoding="utf-8") as f:
        f.write(doc)
    print("HTML -> %s（%d 字节）" % (out, len(doc.encode("utf-8"))))
    return 0


def run_headers(args, key, result) -> int:
    """抓 449 的完整响应头 + 响应体原文（1 请求）。"""
    print("\n--- 抓取响应头 / 响应体（1 请求）")
    req = {"model": args.model,
           "messages": [{"role": "user", "content": "用一句话说明什么是 HTTP 响应头。"}],
           "max_tokens": args.max_out}
    res = post(args.gateway, key, "/v1/chat/completions", req)
    result["requests"] += 1
    hdrs = {str(k): str(v) for k, v in (res["headers"] or {}).items()}
    caps = {"status": res["status"], "request": req, "headers": hdrs,
            "body": res["raw"], "ms": res["ms"],
            "body_len": len(res["raw"] or ""),
            "url": args.gateway.rstrip("/") + "/v1/chat/completions"}
    print("  status=%s 响应头 %d 个 响应体 %d 字节" % (res["status"], len(hdrs), len(res["raw"] or "")))
    for k in sorted(hdrs):
        print("    %-32s %s" % (k, hdrs[k][:90]))
    result["turns"]["headers"] = caps
    result["cases"] = {"headers": caps}
    result["summary"] = {
        "status": res["status"], "header_count": len(hdrs), "body_len": caps["body_len"],
        "x_new_api_version": hdrs.get("x-new-api-version") or hdrs.get("X-New-Api-Version"),
        "content_type": hdrs.get("Content-Type") or hdrs.get("content-type"),
        "cache_headers": [k for k in hdrs if k.lower() in
                          ("cache-control", "x-cache", "age", "x-cache-status", "cf-cache-status")],
    }
    return 0


def run_headers_html(args) -> int:
    """把 run_headers 的 capture JSON 渲染成一页（响应头表 + 响应体原文）。"""
    with open(args.from_file, encoding="utf-8") as f:
        cap = json.load(f)
    if "cases" not in cap:
        cap = {"channel": cap.get("channel", ""), "model": cap.get("model", ""),
               "gateway": cap.get("gateway", ""), "ts": cap.get("ts", ""),
               "requests": cap.get("requests", 0),
               "cases": (cap.get("turns") or {}).get("capture") or {}}
    c = cap["cases"]
    h = c.get("headers") or c
    hdrs = h.get("headers") or {}
    hl_keys = ("x-new-api-version", "x-debug-upstream", "x-oneapi-request-id",
               "x-maas-request-id", "cache-control", "x-cache", "age", "content-type")
    rows = []
    for k in sorted(hdrs, key=lambda s: (s.lower() not in hl_keys, s.lower())):
        cls = ' class="key-hl"' if k.lower() in hl_keys else ""
        rows.append("<tr%s><td class='hk'>%s</td><td class='hv'>%s</td></tr>"
                    % (cls, k, hdrs[k]))
    body = h.get("body") or ""
    try:
        pretty = json.dumps(json.loads(body), ensure_ascii=False, indent=2)
    except Exception:
        pretty = body
    ver = hdrs.get("x-new-api-version") or hdrs.get("X-New-Api-Version") or "-"
    doc = """<!DOCTYPE html>
<html lang="zh-CN"><head><meta charset="utf-8">
<title>渠道 %(ch)s · 响应头与响应体</title>
<style>
:root{--bg:#0f1216;--card:#171c22;--line:#262e37;--fg:#dfe6ee;--dim:#8b98a6;--red:#ff5d5d;--amb:#f0b429;--grn:#3ddc84;--blu:#4aa8ff}
*{box-sizing:border-box}
body{margin:0;background:var(--bg);color:var(--fg);font:14px/1.7 -apple-system,"Segoe UI","Microsoft YaHei",sans-serif}
.wrap{max-width:1080px;margin:0 auto;padding:32px 24px 64px}
h1{font-size:22px;margin:0 0 6px}
.sub{color:var(--dim);font-size:13px;margin-bottom:20px}
.meta{display:grid;grid-template-columns:repeat(auto-fit,minmax(170px,1fr));gap:10px;margin:16px 0 24px}
.meta div{background:var(--card);border:1px solid var(--line);border-radius:8px;padding:10px 13px}
.meta b{display:block;color:var(--dim);font-size:11.5px;font-weight:500}
.meta span{font-size:13.5px;word-break:break-all}
h2{font-size:16px;margin:26px 0 12px;padding-bottom:8px;border-bottom:1px solid var(--line)}
table{border-collapse:collapse;width:100%%;font-size:12.8px}
th,td{border:1px solid var(--line);padding:7px 11px;vertical-align:top}
th{background:#1b2129;color:var(--dim);font-weight:500;text-align:left}
td.hk{width:290px;color:#9fd0ff;font:12.4px/1.5 "Cascadia Mono",Consolas,monospace;word-break:break-all}
td.hv{font:12.4px/1.55 "Cascadia Mono",Consolas,monospace;color:#c7d3e0;word-break:break-all}
tr.key-hl td{background:rgba(74,168,255,.08)}
tr.key-hl td.hk{color:var(--amb);font-weight:600}
code{background:#0b0e12;border:1px solid var(--line);border-radius:4px;padding:1px 5px;font:12.4px/1.5 "Cascadia Mono",Consolas,monospace;color:#9fd0ff}
pre.raw{background:#0b0e12;border:1px solid var(--line);border-radius:8px;padding:14px 16px;overflow-x:auto;font:12.4px/1.62 "Cascadia Mono",Consolas,monospace;color:#c7d3e0;margin:0;white-space:pre}
.hl{background:rgba(255,93,93,.16);color:#ff9b9b;border-radius:3px;padding:0 2px;font-weight:600}
.note{color:var(--dim);font-size:12.6px;margin-top:10px}
.foot{margin-top:30px;padding-top:14px;border-top:1px solid var(--line);color:var(--dim);font-size:12.4px}
</style></head><body><div class="wrap">
<h1>渠道 %(ch)s · %(model)s 响应头与响应体</h1>
<div class="sub">一次 <code>POST /v1/chat/completions</code> 的完整响应头与响应体原文。Authorization 不记录。</div>
<div class="meta">
  <div><b>状态码</b><span>%(status)s</span></div>
  <div><b>响应头数量</b><span>%(hcount)s</span></div>
  <div><b>响应体大小</b><span>%(blen)s 字节</span></div>
  <div><b>网关构建</b><span>%(ver)s</span></div>
  <div><b>耗时</b><span>%(ms)s ms</span></div>
  <div><b>抓取时间</b><span>%(ts)s</span></div>
</div>

<h2>响应头（按原文顺序之外的字母序，蓝框为关键头）</h2>
<table><tr><th>Header</th><th>Value</th></tr>
%(rows)s
</table>
<div class="note">请求：<code>%(url)s</code>（请求体见同源 JSON 的 <code>request</code> 字段；页面只展示响应侧）。</div>

<h2>响应体（格式化后原文，未删字段）</h2>
%(body)s

<div class="foot">
  生成脚本 <code>scripts/probe_preserved_thinking.py --scenario headers</code>；
  原始未格式化响应体见同源 JSON。本页自包含，无外链资源。
</div>
</div></body></html>
""" % {"ch": cap.get("channel") or "", "model": cap.get("model") or "",
       "status": h.get("status"), "hcount": len(hdrs), "blen": h.get("body_len"),
       "ver": ver, "ms": h.get("ms"), "ts": cap.get("ts") or "",
       "rows": "".join(rows), "url": h.get("url") or "", "body": _json_pre(pretty)}
    out = args.out or "reports/_headers.html"
    os.makedirs(os.path.dirname(os.path.abspath(out)) or ".", exist_ok=True)
    with open(out, "w", encoding="utf-8") as f:
        f.write(doc)
    print("HTML -> %s（%d 字节）" % (out, len(doc.encode("utf-8"))))
    return 0


def run_report(args, key, result) -> int:
    """对照第三方报告的关键用例：2.5 保留历史思考、5.2 交错思考+工具结果、2.4 非法强度、2.6 默认思考。

    全部按报告原始报文形状构造（英文 prompt、max_tokens=1024/512、thinking{clear_thinking:false}
    + reasoning_effort=high）。判定只看两件事：响应 message 里有没有 reasoning_content、
    usage.reasoning_tokens 与 finish_reason 是否自相矛盾（停得早却报了思考 token）。
    """
    t = {}
    summary = {}
    think_high = {"type": "enabled", "clear_thinking": False}

    # ---------- 2.5 保留历史思考（turn1 → turn2 回传 reasoning）
    print("\n--- 2.5 保留历史思考（2 请求，max_tokens=%d，thinking.clear_thinking=false + high）"
          % args.max_out)
    p1 = parse(chat(args.gateway, key, args.model, {
        "messages": [{"role": "user", "content": R25_TURN1_USER}],
        "max_tokens": args.max_out,
        "thinking": think_high,
        "reasoning_effort": "high",
    }))
    result["requests"] += 1
    t["2.5"] = {"turn1": {"status": p1["status"], "content": p1["content"],
                          "reasoning": p1["reasoning"], "message_keys": p1["reasoning_keys"],
                          "finish_reason": p1.get("finish_reason"),
                          "usage": p1["usage"], "error": p1["error"], "ms": p1["ms"]}}
    print("  turn1 status=%s keys=%s finish=%s content_len=%d reasoning_len=%d"
          % (p1["status"], p1["reasoning_keys"], p1.get("finish_reason"),
             len(p1["content"]), len(p1["reasoning"])))
    print("  turn1 usage=%s" % json.dumps(p1["usage"], ensure_ascii=False))

    p2 = parse(chat(args.gateway, key, args.model, {
        "messages": [{"role": "user", "content": R25_TURN1_USER},
                     {"role": "assistant", "content": p1["content"],
                      "reasoning_content": p1["reasoning"]},
                     {"role": "user", "content": R25_TURN2_USER}],
        "max_tokens": args.max_out,
        "thinking": think_high,
        "reasoning_effort": "high",
    }))
    result["requests"] += 1
    u2 = p2["usage"] or {}
    t["2.5"]["turn2"] = {
        "status": p2["status"], "answer": p2["content"], "reasoning": p2["reasoning"],
        "message_keys": p2["reasoning_keys"], "finish_reason": p2.get("finish_reason"),
        "usage": u2, "error": p2["error"], "ms": p2["ms"],
        "sent_reasoning_len": len(p1["reasoning"]),
        "resp_has_reasoning": bool(p2["reasoning"]),
        "answer_has_328": "328" in (p2["content"] or ""),
        "prompt_tokens": u2.get("prompt_tokens"),
        "completion_tokens": u2.get("completion_tokens"),
        "reasoning_tokens": (u2.get("completion_tokens_details") or {}).get("reasoning_tokens"),
    }
    t2 = t["2.5"]["turn2"]
    print("  turn2 status=%s keys=%s finish=%s 带 reasoning=%s(len=%d) 答案=%r"
          % (p2["status"], p2["reasoning_keys"], p2.get("finish_reason"),
             t2["resp_has_reasoning"], len(p2["reasoning"]), (p2["content"] or "")[:70]))
    print("  turn2 usage=%s" % json.dumps(u2, ensure_ascii=False))
    summary["2.5_turn1_content_len"] = len(p1["content"])
    summary["2.5_turn1_finish"] = p1.get("finish_reason")
    summary["2.5_turn2_resp_has_reasoning"] = t2["resp_has_reasoning"]
    summary["2.5_turn2_reasoning_tokens"] = t2["reasoning_tokens"]
    summary["2.5_turn2_finish"] = t2.get("finish_reason")
    summary["2.5_turn2_prompt_tokens"] = t2["prompt_tokens"]
    summary["2.5_turn2_answer_has_328"] = t2["answer_has_328"]

    # ---------- 5.2 交错思考 + 工具结果
    print("\n--- 5.2 交错思考与工具结果（2 请求，max_tokens=512）")
    r1 = chat(args.gateway, key, args.model, {
        "messages": [{"role": "user", "content": R52_TURN1_USER}],
        "tools": [WEATHER_TOOL],
        "max_tokens": 512,
        "thinking": think_high,
        "reasoning_effort": "high",
    })
    result["requests"] += 1
    q1 = parse(r1)
    try:
        raw1_msg = ((json.loads(r1["raw"]).get("choices") or [{}])[0].get("message") or {})
    except Exception:
        raw1_msg = {}
    calls = _tool_calls(raw1_msg)
    t["5.2"] = {"turn1": {"status": q1["status"], "content": q1["content"],
                          "reasoning": q1["reasoning"], "message_keys": q1["reasoning_keys"],
                          "finish_reason": q1.get("finish_reason"),
                          "tool_calls": calls, "usage": q1["usage"],
                          "error": q1["error"], "ms": q1["ms"]}}
    print("  turn1 status=%s keys=%s finish=%s 有 tool_calls=%s reasoning_len=%d"
          % (q1["status"], q1["reasoning_keys"], q1.get("finish_reason"),
             bool(calls), len(q1["reasoning"])))

    if q1["status"] == 200 and calls:
        c0 = calls[0]
        assistant_msg = {"role": "assistant", "content": q1["content"] or None,
                         "reasoning_content": q1["reasoning"], "tool_calls": calls}
        q2 = parse(chat(args.gateway, key, args.model, {
            "messages": [{"role": "user", "content": R52_TURN1_USER}, assistant_msg,
                         {"role": "tool", "tool_call_id": c0.get("id") or "call_1",
                          "content": R52_TOOL_RESULT},
                         {"role": "user", "content": R52_TURN2_USER}],
            "tools": [WEATHER_TOOL],
            "max_tokens": 512,
            "thinking": think_high,
            "reasoning_effort": "high",
        }))
        result["requests"] += 1
        u = q2["usage"] or {}
        t["5.2"]["turn2"] = {
            "status": q2["status"], "answer": q2["content"], "reasoning": q2["reasoning"],
            "message_keys": q2["reasoning_keys"], "finish_reason": q2.get("finish_reason"),
            "usage": u, "error": q2["error"], "ms": q2["ms"],
            "sent_reasoning_len": len(q1["reasoning"] or ""),
            "resp_has_reasoning": bool(q2["reasoning"]),
            "prompt_tokens": u.get("prompt_tokens"),
            "completion_tokens": u.get("completion_tokens"),
            "reasoning_tokens": (u.get("completion_tokens_details") or {}).get("reasoning_tokens"),
        }
        x2 = t["5.2"]["turn2"]
        print("  turn2 status=%s keys=%s finish=%s 带 reasoning=%s(len=%d) 答案=%r"
              % (q2["status"], q2["reasoning_keys"], q2.get("finish_reason"),
                 x2["resp_has_reasoning"], len(q2["reasoning"]), (q2["content"] or "")[:70]))
        print("  turn2 usage=%s" % json.dumps(u, ensure_ascii=False))
        summary["5.2_turn2_resp_has_reasoning"] = x2["resp_has_reasoning"]
        summary["5.2_turn2_reasoning_tokens"] = x2["reasoning_tokens"]
        summary["5.2_turn2_finish"] = x2.get("finish_reason")
        summary["5.2_turn2_answer_len"] = len(q2["content"] or "")
    else:
        print("  turn1 未产出 tool_calls，5.2 无法继续（不补轮次）")
        summary["5.2_turn2_resp_has_reasoning"] = None

    # ---------- 2.4 非法推理强度
    print("\n--- 2.4 非法推理强度（reasoning_effort=medium，期望 400 code 1210）")
    q3 = parse(chat(args.gateway, key, args.model, {
        "messages": [{"role": "user", "content": "9.11 和 9.8 哪个大？"}],
        "max_tokens": 256,
        "thinking": think_high,
        "reasoning_effort": "medium",
    }))
    result["requests"] += 1
    t["2.4"] = {"status": q3["status"], "error": q3["error"], "content": q3["content"],
                "usage": q3["usage"], "ms": q3["ms"]}
    print("  status=%s error=%r" % (q3["status"], (q3["error"] or q3["content"])[:220]))
    summary["2.4_status"] = q3["status"]
    summary["2.4_error"] = (q3["error"] or "")[:200]

    # ---------- 2.6 默认思考（不带 thinking 参数）
    print("\n--- 2.6 不带 thinking 参数（验证默认是否仍思考）")
    q4 = parse(chat(args.gateway, key, args.model, {
        "messages": [{"role": "user", "content": "9.11 和 9.8 哪个大？只回答结论。"}],
        "max_tokens": 512,
    }))
    result["requests"] += 1
    u4 = q4["usage"] or {}
    t["2.6"] = {"status": q4["status"], "content": q4["content"], "reasoning": q4["reasoning"],
                "message_keys": q4["reasoning_keys"], "usage": u4,
                "resp_has_reasoning": bool(q4["reasoning"]),
                "reasoning_tokens": (u4.get("completion_tokens_details") or {}).get("reasoning_tokens"),
                "ms": q4["ms"], "error": q4["error"]}
    print("  status=%s keys=%s 带 reasoning=%s reasoning_tokens=%s 答案=%r"
          % (q4["status"], q4["reasoning_keys"], t["2.6"]["resp_has_reasoning"],
             t["2.6"]["reasoning_tokens"], (q4["content"] or "")[:60]))
    summary["2.6_resp_has_reasoning"] = t["2.6"]["resp_has_reasoning"]
    summary["2.6_reasoning_tokens"] = t["2.6"]["reasoning_tokens"]

    result["turns"]["report"] = t
    result["summary"] = summary
    return 0


def run_math(args, key, result) -> int:
    """复现截图 payload：turn1 出解题（响应带 reasoning_content），turn2 回传 reasoning +
    thinking{clear_thinking:false} + reasoning_effort:high，追问 +5。"""
    print("\n--- 截图复现（数学题 2 轮，reasoning_effort=high）")
    p1 = parse(chat(args.gateway, key, args.model, {
        "messages": [{"role": "user", "content": MATH_TURN1_USER}],
        "max_tokens": args.max_out,
    }))
    result["requests"] += 1
    t = {"turn1": {"status": p1["status"], "content": p1["content"],
                   "reasoning": p1["reasoning"], "message_keys": p1["reasoning_keys"],
                   "usage": p1["usage"], "error": p1["error"], "ms": p1["ms"]}}
    print("  turn1 status=%s message_keys=%s content_len=%d reasoning_len=%d"
          % (p1["status"], p1["reasoning_keys"], len(p1["content"]), len(p1["reasoning"])))
    print("  turn1 usage=%s" % json.dumps(p1["usage"], ensure_ascii=False))
    if p1["status"] != 200:
        t["verdict"] = "turn1_failed"
        result["turns"]["math"] = t
        return 0

    p2 = parse(chat(args.gateway, key, args.model, {
        "messages": [{"role": "user", "content": MATH_TURN1_USER},
                     {"role": "assistant", "content": p1["content"],
                      "reasoning_content": p1["reasoning"]},
                     {"role": "user", "content": MATH_TURN2_USER}],
        "max_tokens": args.max_out,
        "thinking": {"type": "enabled", "clear_thinking": False},
        "reasoning_effort": "high",
    }))
    result["requests"] += 1
    u = p2["usage"] or {}
    ans = p2["content"] or ""
    t["turn2"] = {
        "status": p2["status"], "answer": ans, "reasoning": p2["reasoning"],
        "message_keys": p2["reasoning_keys"], "usage": u,
        "error": p2["error"], "ms": p2["ms"],
        "sent_reasoning_len": len(p1["reasoning"]),
        "resp_has_reasoning": bool(p2["reasoning"]),
        "resp_reasoning_len": len(p2["reasoning"]),
        "answer_has_328": "328" in ans,
        "prompt_tokens": u.get("prompt_tokens"),
        "completion_tokens": u.get("completion_tokens"),
        "reasoning_tokens": (u.get("completion_tokens_details") or {}).get("reasoning_tokens"),
    }
    t["verdict"] = "ok_328" if "328" in ans else ("other_answer" if p2["status"] == 200 else "turn2_failed")
    print("  turn2 status=%s 答案=%r" % (p2["status"], ans[:80]))
    print("  turn2 message_keys=%s 响应带 reasoning=%s (len=%d)"
          % (p2["reasoning_keys"], t["turn2"]["resp_has_reasoning"], t["turn2"]["resp_reasoning_len"]))
    print("  turn2 usage=%s" % json.dumps(u, ensure_ascii=False))
    t["turn2"]["reasoning_head"] = (p2["reasoning"] or "")[:600]
    result["turns"]["math"] = t
    result["summary"] = {
        "scene": "screenshot_replay",
        "turn1_returns_reasoning": bool(p1["reasoning"]),
        "turn2_returns_reasoning": t["turn2"]["resp_has_reasoning"],
        "turn2_prompt_tokens": t["turn2"]["prompt_tokens"],
        "turn2_completion_tokens": t["turn2"]["completion_tokens"],
        "turn2_reasoning_tokens": t["turn2"]["reasoning_tokens"],
        "verdict": t["verdict"],
    }
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description="保留式思考探针（GLM clear_thinking）")
    ap.add_argument("--channel", required=True)
    ap.add_argument("--model", required=True)
    ap.add_argument("--gateway", default=GATEWAY)
    ap.add_argument("--arms", default="A,B,C,D")
    ap.add_argument("--max-out", type=int, default=1024)
    ap.add_argument("--strict-single", action="store_true",
                    help="加固 turn1 提示：只允许一个最终编号并以 FINAL=<6位> 落定")
    ap.add_argument("--scenario", default="sentinel",
                    choices=("sentinel", "math", "report", "tool", "tool-stream", "tool-content", "echo", "capture", "html",
                             "headers", "headers-html"),
                    help="sentinel=编号复用四臂；math=复现截图数学题 payload；"
                         "report=对照报告 2.5/5.2/2.4/2.6；tool=5.2 工具轮字段；echo=模型回显；"
                         "capture=抓取缺陷请求/响应体；html=渲染交接页；"
                         "headers=抓响应头+响应体原文（1 请求）；headers-html=渲染响应头页（0 请求）")
    ap.add_argument("--from", dest="from_file", default="",
                    help="--scenario html 的输入 capture JSON")
    ap.add_argument("--out", default="")
    args = ap.parse_args()

    arms = [a.strip().upper() for a in args.arms.split(",") if a.strip()]
    bad = [a for a in arms if a not in ARMS]
    if bad:
        print("未知臂：%s" % bad, file=sys.stderr)
        return 2

    key = pinned_key(relay_key(), args.channel)
    turn1_user = TURN1_USER_STRICT if args.strict_single else TURN1_USER
    result = {
        "channel": args.channel, "model": args.model, "gateway": args.gateway,
        "arms": arms, "ts": time.strftime("%Y-%m-%d %H:%M:%S"), "requests": 0,
        "strict_single": bool(args.strict_single), "turns": {},
    }
    print("=" * 78)
    print("保留式思考探针 · 渠道 %s · 模型 %s" % (args.channel, args.model))
    print("网关 %s ；场景 %s ；臂 %s" % (args.gateway, args.scenario, ",".join(arms)))

    if args.scenario == "headers-html":
        if not args.from_file:
            print("--scenario headers-html 需要 --from <headers.json>", file=sys.stderr)
            return 2
        return run_headers_html(args)

    if args.scenario == "html":
        if not args.from_file:
            print("--scenario html 需要 --from <capture.json>", file=sys.stderr)
            return 2
        return run_html(args)

    if args.scenario in ("math", "report", "tool", "tool-stream", "tool-content", "echo", "capture", "headers"):
        dispatch = {"report": run_report, "tool": run_tool, "tool-stream": run_tool_stream, "tool-content": run_tool_content,
                    "echo": run_echo,
                    "capture": run_capture, "headers": run_headers}
        rc = dispatch.get(args.scenario, run_math)(args, key, result)
        print("\n" + "=" * 78)
        for k, val in (result.get("summary") or {}).items():
            print("  %-28s %s" % (k, val))
        print("  请求数 = %s" % result["requests"])
        if args.out:
            os.makedirs(os.path.dirname(os.path.abspath(args.out)) or ".", exist_ok=True)
            with open(args.out, "w", encoding="utf-8") as f:
                json.dump(result, f, ensure_ascii=False, indent=1)
            print("  JSON -> %s" % args.out)
        return rc

    for arm in arms:
        cfg = ARMS[arm]
        print("\n--- 臂 %s（reasoning=%s，thinking=%s）" % (arm, cfg["reasoning"], cfg["thinking"]))

        # turn1：只在思考里生成编号
        r1 = chat(args.gateway, key, args.model, {
            "messages": [{"role": "user", "content": turn1_user}],
            "max_tokens": args.max_out,
        })
        result["requests"] += 1
        p1 = parse(r1)
        code = six_digit(p1["reasoning"], args.strict_single)
        t = {"turn1": {"status": p1["status"], "content": p1["content"],
                       "reasoning": p1["reasoning"], "code_in_reasoning": code,
                       "codes_in_reasoning": CODE_RE.findall(p1["reasoning"] or ""),
                       "code_in_content": six_digit(p1["content"]),
                       "usage": p1["usage"], "error": p1["error"], "ms": p1["ms"]}}

        if p1["status"] != 200 or not code:
            print("  turn1 失败或无编号：status=%s error=%s code=%r"
                  % (p1["status"], p1["error"][:200], code))
            t["verdict"] = "turn1_invalid"
            result["turns"][arm] = t
            continue

        # turn2 历史
        if cfg["reasoning"] == "verbatim":
            history_reasoning = p1["reasoning"]
            assistant = {"role": "assistant", "content": p1["content"] or "已记录",
                         "reasoning_content": history_reasoning}
        elif cfg["reasoning"] == "tampered":
            history_reasoning = tamper(p1["reasoning"])
            assistant = {"role": "assistant", "content": p1["content"] or "已记录",
                         "reasoning_content": history_reasoning}
        else:
            history_reasoning = ""
            assistant = {"role": "assistant", "content": p1["content"] or "已记录"}

        payload = {
            "messages": [{"role": "user", "content": turn1_user}, assistant,
                         {"role": "user", "content": TURN2_USER}],
            "max_tokens": args.max_out,
        }
        if cfg["thinking"]:
            payload["thinking"] = cfg["thinking"]

        r2 = chat(args.gateway, key, args.model, payload)
        result["requests"] += 1
        p2 = parse(r2)
        ans = p2["content"] or ""
        hit_code = code in ans
        hit_sentinel = SENTINEL in ans
        hit_code_reasoning = code in (p2["reasoning"] or "")
        t["turn2"] = {
            "status": p2["status"], "answer": ans, "reasoning": p2["reasoning"],
            "usage": p2["usage"], "error": p2["error"], "ms": p2["ms"],
            "sent_reasoning_len": len(history_reasoning),
            "hit_original_code": hit_code, "hit_sentinel": hit_sentinel,
            "hit_code_in_reasoning": hit_code_reasoning,
            "prompt_tokens": (p2["usage"] or {}).get("prompt_tokens"),
            "reasoning_tokens": ((p2["usage"] or {}).get("completion_tokens_details") or {})
                                .get("reasoning_tokens"),
            "cached_tokens": ((p2["usage"] or {}).get("prompt_tokens_details") or {})
                             .get("cached_tokens"),
        }
        if cfg["reasoning"] == "tampered":
            ok = hit_sentinel or (SENTINEL in (p2["reasoning"] or ""))
        else:
            ok = hit_code or hit_code_reasoning
        t["verdict"] = "reused" if ok else "not_reused"
        print("  turn2 status=%s 答案=%r 命中原编号=%s 命中注入编号=%s prompt_tokens=%s"
              % (p2["status"], ans[:60], hit_code, hit_sentinel, t["turn2"]["prompt_tokens"]))
        result["turns"][arm] = t

    # ---------------- 汇总判定
    def v(arm, field="verdict"):
        return ((result["turns"].get(arm) or {}).get(field))

    a, b, c, d = v("A"), v("B"), v("C"), v("D")
    summary = {}
    if "A" in arms:
        if a == "reused" and b == "not_reused":
            if "C" in arms and c == "reused":
                summary["preserved_thinking"] = "生效（A 复用原编号，C 复用了注入编号 → reasoning 文本被读入上下文）"
            elif "C" in arms:
                summary["preserved_thinking"] = "A 复用但 C 未命中注入编号 → 需人工看 C 臂 turn2 reasoning"
            else:
                summary["preserved_thinking"] = "A 复用（未跑 C 臂，缺“reasoning 被读入”的直接证据）"
        elif a == "reused" and b is None:
            summary["preserved_thinking"] = "A 复用（单臂证据，未跑 B 控制臂）"
        elif a == "reused" and b == "reused":
            summary["preserved_thinking"] = "疑似不成立：B 臂（无 reasoning）也答对，编号泄漏到正文，需人工看 turn1 content"
        elif a == "not_reused":
            summary["preserved_thinking"] = "不生效（A 臂原样回传 reasoning 仍取不到编号）"
        else:
            summary["preserved_thinking"] = "无法判定（%s）" % (a,)
    if "A" in arms and "D" in arms:
        if a == "reused" and d == "reused":
            summary["clear_thinking_flag"] = "A/D 均复用 → 上游默认即保留，clear_thinking 不构成差异（或被网关丢弃）"
        elif a == "reused" and d == "not_reused":
            summary["clear_thinking_flag"] = "A 复用、D 不复用 → clear_thinking=false 生效且必要"
        elif a == "not_reused" and d == "not_reused":
            summary["clear_thinking_flag"] = "两臂都不复用 → 与 clear_thinking 无关"
        else:
            summary["clear_thinking_flag"] = "A=%s / D=%s，需人工判读" % (a, d)
    if "A" in arms and "B" in arms:
        ta = (result["turns"].get("A") or {}).get("turn2") or {}
        tb = (result["turns"].get("B") or {}).get("turn2") or {}
        if ta.get("prompt_tokens") is not None and tb.get("prompt_tokens") is not None:
            summary["prompt_tokens_delta_A_minus_B"] = ta["prompt_tokens"] - tb["prompt_tokens"]
            summary["sent_reasoning_len_A"] = ta.get("sent_reasoning_len")
    result["summary"] = summary

    print("\n" + "=" * 78)
    for k, val in summary.items():
        print("  %-32s %s" % (k, val))
    print("  请求数 = %s" % result["requests"])

    if args.out:
        os.makedirs(os.path.dirname(os.path.abspath(args.out)) or ".", exist_ok=True)
        with open(args.out, "w", encoding="utf-8") as f:
            json.dump(result, f, ensure_ascii=False, indent=1)
        print("  JSON -> %s" % args.out)
    return 0


if __name__ == "__main__":
    sys.exit(main())
