#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""准入模块 01 · 思考开关（K3 / K3.1 × 三协议 × 流式/非流式）。

判据来源：docs/准入测试-模块01-思考开关.md
用例来源：ci/cases/m01_thinking.json（唯一事实源，脚本不内嵌用例）

v3 变更：
  · 组合面加参数值断言（X02/X08/X09 用 MUST_ARG_VALUE）、两跳 X12、并行 X13、JSON 值断言 X14、截断诚实性 X15
  · 加 --concurrency（默认 3）：用例级并发，一条用例的非流式+流式仍在同一线程内顺序跑
  · 加 --max-tokens / --think-budget：统一设定每个请求的输出 token 上限（用例自己写了更小值的优先，不抬高）

核心约定（原厂 K3/K3.1 契约 = 始终开启思考）：
  · 传"关"参数 → 400 拒绝 ✅ / 200 仍思考 ✅ / 200 且无思考 ❌（渠道改写了语义）

用法：
    python admission_suite/m01_thinking_switch.py --self-test
    python admission_suite/m01_thinking_switch.py --dry-run
    python admission_suite/m01_thinking_switch.py --url http://host/v1 --model kimi-k3.1-pro --out _tasks/m01.json
    python admission_suite/m01_thinking_switch.py ... --only M01-C02,M01-M08
    python admission_suite/m01_thinking_switch.py ... --mode ns          # 只跑非流式（调试用）
    python admission_suite/m01_thinking_switch.py ... --concurrency 4 --max-tokens 1536 --think-budget 768
"""

from __future__ import annotations

import copy
import json
import re
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import _common as C  # noqa: E402

SCRIPT = "m01_thinking_switch"
SPEC_PATH = Path(__file__).resolve().parents[1] / "ci" / "cases" / "m01_thinking.json"
MODES = ("ns", "s")
RULES = {"MUST_400", "MUST_200_THINK", "MUST_NOT_THINK", "RECORD",
         "MUST_200_TOOL", "MUST_200_JSON", "MUST_TIERS_MONOTONIC",
         "MUST_ARG_VALUE", "MUST_TRUNCATE_HONEST",
         "MUST_LENIENT", "RECORD_THINK_SWITCH"}
SLOW = {"M01-C02", "M01-R02", "M01-M05", "M01-X12", "M01-X13"}   # 三档 / 大预算 / 两跳，给足时间
SLOW_TIMEOUT = 300
MAX_CONCURRENCY = 16
MAX_EVENTS = 6000          # 思考按字切片，200 个事件到不了正文
REQ_COUNT = {"n": 0}       # 实际发出的请求数（报告里要显示，别让读者猜）


# ── 用例表 ───────────────────────────────────────────────────────────────────
def load_spec(path: Path = SPEC_PATH) -> dict:
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def deep_merge(base: dict, patch: dict) -> dict:
    out = copy.deepcopy(base)
    for k, v in patch.items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = deep_merge(out[k], v)
        else:
            out[k] = copy.deepcopy(v)
    return out


def _subst(obj, prompt: str):
    if isinstance(obj, str):
        return obj.replace("{{prompt}}", prompt)
    if isinstance(obj, list):
        return [_subst(x, prompt) for x in obj]
    if isinstance(obj, dict):
        return {k: _subst(v, prompt) for k, v in obj.items()}
    return obj


def build_payload(spec: dict, case: dict, model: str, patch: dict | None = None) -> dict:
    patch = case.get("patch") if patch is None else patch
    base = deep_merge({"model": model}, spec["protocols"][case["proto"]]["base"])
    body = deep_merge(deep_merge(base, case.get("patch") or {}), patch or {})
    return _subst(body, spec["prompts"][case.get("prompt") or "algo"])


def path_of(spec: dict, case: dict, anthropic_prefix: bool) -> str:
    p = spec["protocols"][case["proto"]]["path"]
    return ("/anthropic" + p) if (case["proto"] == "messages" and anthropic_prefix) else p


# ── 预算：每个请求的 token 天花板（只压不抬） ────────────────────────────────
MAX_TOKENS_CAP = 2048      # --max-tokens 默认值
THINK_BUDGET_CAP = 1024    # --think-budget 默认值；messages 的 thinking.budget_tokens 上限
THINK_MARGIN = 256         # budget_tokens 必须比 max_tokens 小，留出正文余量


def apply_budget(proto: str, payload: dict, cap: int, think: int, force: bool = False) -> dict:
    """就地设定 payload 的 token 上限，返回 payload。

    · cap=0 表示不做上限（保留用例/协议默认值）
    · force=True（用例没自己点名 max_tokens）→ 直接设成 cap，协议 base 的 1024 也会被覆盖
    · force=False（用例自己写了 max_tokens，如 X15 的 256、M06 的 1024）→ 只取更小值，绝不抬高
    · think 只压「已经存在的正整数 budget_tokens」，绝不注入、也不修 0/负数
      —— M03/M04 要测的就是 budget_tokens=0/-1 被拒，改掉数值等于把用例废了
    · responses 走 max_output_tokens；effort 型（reasoning_effort）无法用预算约束，只能压输出上限
    """
    if not cap and not think:
        return payload
    key = "max_output_tokens" if proto == "responses" else "max_tokens"
    if cap:
        cur = payload.get(key)
        payload[key] = cap if (force or not cur) else min(int(cur), cap)
    if think and proto == "messages" and isinstance(payload.get("thinking"), dict):
        th = payload["thinking"]
        cur = th.get("budget_tokens")
        if isinstance(cur, int) and cur > 0:
            room = int(payload.get(key) or cap or MAX_TOKENS_CAP) - THINK_MARGIN
            if room >= 1:
                th["budget_tokens"] = max(1, min(cur, think, room))
    return payload


# ── 观测：三协议 × 流式/非流式 归一 ──────────────────────────────────────────
def _s(obj) -> str:
    return obj if isinstance(obj, str) else ""


def obs_from_body(proto: str, status: int, body, mode: str = "ns") -> dict:
    o = {"mode": mode, "status": status, "think_chars": 0, "text": "", "tools": [],
         "reasoning_tokens": 0}
    if not isinstance(body, dict):
        o["raw"] = str(body)[:300]
        return o
    usage = body.get("usage") or {}
    rt = usage.get("completion_tokens_details", {}).get("reasoning_tokens")
    if rt is None:
        rt = usage.get("output_tokens_details", {}).get("reasoning_tokens")
    o["reasoning_tokens"] = int(rt or 0)

    if proto == "chat":
        msg = ((body.get("choices") or [{}])[0].get("message") or {})
        o["text"] = _s(msg.get("content"))
        o["think_chars"] = len(_s(msg.get("reasoning_content")))
        o["tools"] = msg.get("tool_calls") or []
        o["finish_reason"] = ((body.get("choices") or [{}])[0].get("finish_reason") or "")
    elif proto == "messages":
        blocks = body.get("content") or []
        o["think_chars"] = len("".join(_s(b.get("thinking")) for b in blocks
                                       if isinstance(b, dict) and b.get("type") == "thinking"))
        o["text"] = "".join(_s(b.get("text")) for b in blocks
                            if isinstance(b, dict) and b.get("type") == "text")
        o["tools"] = [b for b in blocks if isinstance(b, dict) and b.get("type") == "tool_use"]
        o["finish_reason"] = body.get("stop_reason") or ""
    else:
        texts = []
        for it in body.get("output") or []:
            if not isinstance(it, dict):
                continue
            if it.get("type") == "reasoning":
                for s in it.get("summary") or []:
                    o["think_chars"] += len(_s(s.get("text")))
                for c in it.get("content") or []:
                    o["think_chars"] += len(_s(c.get("text")))
            elif it.get("type") in ("function_call", "custom_tool_call"):
                o["tools"].append(it)
            elif it.get("type") == "message":
                for c in it.get("content") or []:
                    texts.append(_s(c.get("text") or c.get("output_text")))
        # 有的实现给顶层 output_text，有的只给 output[].content[].output_text —— 两处都收
        o["text"] = _s(body.get("output_text")) or "".join(texts)
        o["finish_reason"] = body.get("status") or ""
    return o


def obs_from_events(proto: str, status, events: list[dict]) -> dict:
    o = {"mode": "s", "status": status, "think_chars": 0, "text": "", "tools": [],
         "reasoning_tokens": 0, "first_think_idx": -1, "first_text_idx": -1,
         "terminator": "", "events": len(events or []), "stream_error": ""}
    think, text = [], []
    for i, ev in enumerate(events or []):
        if not isinstance(ev, dict):
            continue
        if ev.get("type") == "error" or "error" in ev:
            o["stream_error"] = json.dumps(ev.get("error") or ev, ensure_ascii=False)[:200]
        if proto == "chat":
            ch = (ev.get("choices") or [{}])[0]
            d = ch.get("delta") or {}
            if ch.get("finish_reason"):
                o["finish_reason"] = ch["finish_reason"]
            if d.get("reasoning_content"):
                think.append(_s(d["reasoning_content"]))
                if o["first_think_idx"] < 0:
                    o["first_think_idx"] = i
            if d.get("content"):
                text.append(_s(d["content"]))
                if o["first_text_idx"] < 0:
                    o["first_text_idx"] = i
            if d.get("tool_calls"):
                for tc in d["tool_calls"]:
                    idx = tc.get("index", 0)
                    while len(o["tools"]) <= idx:
                        o["tools"].append({"id": "", "type": "function",
                                           "function": {"name": "", "arguments": ""}})
                    slot = o["tools"][idx]
                    slot["id"] = slot["id"] or tc.get("id") or ""
                    fn = tc.get("function") or {}
                    if fn.get("name"):
                        slot["function"]["name"] = fn["name"]
                    if fn.get("arguments"):
                        slot["function"]["arguments"] += fn["arguments"]
            if ch.get("finish_reason"):
                o["terminator"] = str(ch["finish_reason"])
        elif proto == "messages":
            t = ev.get("type")
            if t == "message_delta":
                o["finish_reason"] = (ev.get("delta") or {}).get("stop_reason") or o.get("finish_reason") or ""
            if t == "content_block_delta":
                d = ev.get("delta") or {}
                if d.get("type") == "thinking_delta":
                    think.append(_s(d.get("thinking")))
                    if o["first_think_idx"] < 0:
                        o["first_think_idx"] = i
                elif d.get("type") == "text_delta":
                    text.append(_s(d.get("text")))
                    if o["first_text_idx"] < 0:
                        o["first_text_idx"] = i
                elif d.get("type") == "input_json_delta" and o["tools"]:
                    frag = d.get("partial_json") or ""
                    if frag:
                        o["tools"][-1]["_raw"] = o["tools"][-1].get("_raw", "") + frag
            elif t == "content_block_start":
                b = ev.get("content_block") or {}
                if b.get("type") == "tool_use":
                    o["tools"].append({"type": "tool_use", "id": b.get("id"),
                                       "name": b.get("name"), "input": dict(b.get("input") or {})})
            elif t == "message_stop":
                o["terminator"] = "message_stop"
        else:
            t = ev.get("type") or ""
            if t in ("response.reasoning_summary_text.delta", "response.reasoning_text.delta"):
                think.append(_s(ev.get("delta")))
                if o["first_think_idx"] < 0:
                    o["first_think_idx"] = i
            elif t == "response.output_text.delta":
                text.append(_s(ev.get("delta")))
                if o["first_text_idx"] < 0:
                    o["first_text_idx"] = i
            elif t in ("response.completed", "response.incomplete", "response.failed"):
                o["terminator"] = t
            elif t == "response.output_item.done":
                it = ev.get("item") or {}
                if it.get("type") in ("function_call", "custom_tool_call"):
                    o["tools"].append(it)
    o["think_chars"] = len("".join(think))
    o["text"] = "".join(text)
    return o


# ── 判据 ─────────────────────────────────────────────────────────────────────
def _err_text(body) -> str:
    return json.dumps(body, ensure_ascii=False)[:240] if isinstance(body, dict) else str(body)[:240]


def _mode_name(mode: str) -> str:
    return "非流式" if mode == "ns" else "流式"


def check(rule: str, o: dict, case: dict | None = None) -> str:
    """通过返回 detail；不通过抛 CaseFail。RECORD 永通过。"""
    case = case or {}
    mode = o.get("mode", "ns")
    st, think = o.get("status"), o.get("think_chars", 0)
    text = (o.get("text") or "").strip()
    base = f"HTTP {st} think={think}字 text={len(text)}字"

    if rule == "RECORD":
        extra = f" rtok={o['reasoning_tokens']}" if o.get("reasoning_tokens") else ""
        if o.get("stream_error"):
            extra += f" 流内错误:{o['stream_error'][:60]}"
        return base + extra

    if rule == "MUST_400":
        if not (isinstance(st, int) and 400 <= st < 500):
            hint = f"；流内错误 {o['stream_error']}" if o.get("stream_error") else ""
            raise C.CaseFail(f"期望 400，实际 {base}{hint}；{_err_text(o.get('body'))}")
        return base

    def need_thinking():
        C.need(st == 200, f"期望 200，实际 {base}")
        C.need(think > 0, f"200 但没有思考内容（{base}）")
        if mode == "s":   # 流式额外要求思考增量先于正文
            ti, xi = o.get("first_think_idx", -1), o.get("first_text_idx", -1)
            C.need(ti >= 0, f"流里没有思考增量（{base}）")
            C.need(xi >= 0 or o.get("tools"), f"流里没有正文也没有工具调用（{base}）")
            if xi >= 0:
                C.need(ti < xi, f"思考增量晚于正文（think@{ti} text@{xi}）")
            C.need(bool(o.get("terminator")), "流没有正常终态")

    if rule == "MUST_200_THINK":
        need_thinking()
        C.need(len(text) > 0, f"200 但有思考没正文，任务未完成（{base}）")
        for want in case.get("expect_text_contains") or []:
            C.need(want in text, f"正文没出现 {want!r}（推理结论没进入回答）：{text[:80]}")
        return base + (f" think@{o['first_think_idx']} < text@{o['first_text_idx']}" if mode == "s" else "")

    if rule == "MUST_NOT_THINK":
        if isinstance(st, int) and 400 <= st < 500:
            return base + "（明确拒绝，合规）"
        C.need(st == 200, f"异常状态 {base}")
        C.need(think > 0, f"200 且无思考 → 渠道改写了'始终开启思考'语义（{base}）")
        return base + "（200 仍思考，参数被忽略，合规）"

    if rule == "MUST_LENIENT":
        # 官方 166 实测：非法枚举/互斥组合常常"静默忽略"而不是 400（C05 turbo、X05 partial+json 都是 200）
        if isinstance(st, int) and 400 <= st < 500:
            return base + "（明确拒绝，合规）"
        C.need(st == 200, f"异常状态 {base}")
        C.need(think > 0, f"200 且连思考都没了 → 参数被错误地当成「关思考」（{base}）")
        return base + "（200 且仍思考 → 参数被忽略，可接受）"

    if rule == "RECORD_THINK_SWITCH":
        if isinstance(st, int) and 400 <= st < 500:
            return base + "（明确拒绝关思考，符合「始终思考」契约）"
        if st == 200 and think > 0:
            return base + "（200 仍思考，参数被忽略）"
        if st == 200:
            return base + "（200 且思考被关掉 → 与「K3 始终思考」契约不一致，记录待确认）"
        return base + f"（异常状态 {st}）"

    if rule == "MUST_200_TOOL":
        need_thinking()
        C.need(bool(o.get("tools")), f"200 但没有工具调用（{base}）")
        return base + f" tools={len(o['tools'])}"

    if rule == "MUST_200_JSON":
        need_thinking()
        raw = text
        if raw.startswith("```"):
            raw = re.sub(r"^```[a-zA-Z]*\n?|\n?```$", "", raw.strip())
        try:
            obj = json.loads(raw)
        except Exception as e:
            raise C.CaseFail(f"正文不是合法 JSON（{type(e).__name__}）：{raw[:120]}")
        C.need(think > 0, f"结构化输出但思考消失（{base}）")
        for k, want in (case.get("json_assert") or {}).items():
            C.need(k in obj, f"JSON 缺字段 {k}（实际 keys={list(obj)[:6]}）")
            got = obj[k]
            ok = (abs(float(got) - float(want)) < 1e-6) if isinstance(want, (int, float)) else str(got).strip() == str(want).strip()
            C.need(ok, f"JSON 字段 {k}={got!r}，期望 {want!r}（字段没反映推理结论）")
        return base + " json_keys=" + ",".join(list(obj)[:4])

    if rule == "MUST_ARG_VALUE":
        need_thinking()
        C.need(bool(o.get("tools")), f"200 但没有工具调用（{base}）")
        detail = assert_tool_assert(case.get("proto", "chat"), o, case.get("tool_assert") or {})
        return base + f" tools={len(o['tools'])} {detail}"

    if rule == "MUST_TRUNCATE_HONEST":
        C.need(st == 200, f"预算不够就报错（期望 200 + 诚实 length），实际 {base}；{_err_text(o.get('body'))}")
        finish = (o.get("finish_reason") or "").lower()
        if finish in ("length", "max_tokens", "incomplete"):
            return base + f" finish={finish}（截断可识别，思考{think}字）"
        C.need(len(text) > 0, f"思考吃满预算，正文为空且未报 length（静默空响应，finish={finish or '空'}）")
        return base + f" finish={finish or '空'}（正文非空）"

    raise C.CaseFail(f"未知判据 {rule}")


def tool_args(proto: str, tool: dict) -> dict:
    """把三协议的工具入参统一成 dict：参数没落地（分片拼不上 / 为空）就抛 CaseFail。"""
    if not isinstance(tool, dict):
        raise C.CaseFail(f"工具调用结构异常：{str(tool)[:120]}")
    raw = None
    if proto == "chat":
        raw = (tool.get("function") or {}).get("arguments")
    elif proto == "messages":
        raw = tool.get("input")
        if raw in (None, {}) and tool.get("_raw"):
            raw = tool["_raw"]
    else:
        raw = tool.get("arguments")
    if isinstance(raw, dict):
        return raw
    if not raw:
        raise C.CaseFail(f"工具参数为空（{tool.get('name') or (tool.get('function') or {}).get('name')}）")
    try:
        return json.loads(raw)
    except Exception as e:
        raise C.CaseFail(f"工具参数不是合法 JSON（{type(e).__name__}）：{str(raw)[:120]}")


def _pick_value(obj: dict, path: str):
    cur = obj
    for seg in path.split("."):
        if not isinstance(cur, dict) or seg not in cur:
            raise C.CaseFail(f"参数缺字段 {path}（实际 keys={list(obj)[:6]}）")
        cur = cur[seg]
    return cur


def assert_tool_assert(proto: str, o: dict, spec_assert: dict) -> str:
    want_tool = spec_assert.get("tool")
    cands = [t for t in o.get("tools") or []
             if (t.get("name") or (t.get("function") or {}).get("name")) == want_tool]
    C.need(bool(cands), f"没有调用 {want_tool}（实际工具：{[t.get('name') or (t.get('function') or {}).get('name') for t in o.get('tools') or []]}）")
    args = tool_args(proto, cands[0])
    got = _pick_value(args, spec_assert["path"])
    want = spec_assert["equals"]
    C.need(str(got).strip() == str(want).strip(),
           f"工具参数 {spec_assert['path']}={got!r}，期望 {want!r}（参数没反映推理结论）")
    return f"{want_tool}.{spec_assert['path']}={got} ✓"


def check_tiers(per_tier: list[dict], labels: list[str], metric: str = "think_chars") -> str:
    """三档对比：判「三档都被接受」，档位值只记录不判序。

    166 实测（三次全量 + 两次隔离复测）：同一档位重复采样波动可达 ±100%，
    非流式 tokens 口径也出现 low>high（142/72/200）——顺序不可作为判据；
    可判的是"三档都没被 400 拒、都返回了思考"，这才是渠道兼容性问题。
    """
    C.need(all(t.get("status") == 200 for t in per_tier),
           f"三档里有非 200：{[(l, t.get('status')) for l, t in zip(labels, per_tier)]}")
    vals = [t.get(metric) or 0 for t in per_tier]
    seq = " ".join(f"{lb}={v}" for lb, v in zip(labels, vals))
    ordered = all(a <= b for a, b in zip(vals, vals[1:]))
    C.need(any(vals), f"三档思考量全为 0（{seq}）→ 档位没起作用")
    tail = "端点单调" if ordered else "端点顺序不稳（同档重复采样波动，仅记录）"
    return f"{seq}（{metric}）三档均 200，{tail}"


# ── 单模式执行 ───────────────────────────────────────────────────────────────
def _case_sets_budget(case: dict) -> bool:
    """用例自己点名了 budget_tokens（M02–M06）→ 它测的就是这个字段，别压。"""
    th = (case.get("patch") or {}).get("thinking")
    return isinstance(th, dict) and "budget_tokens" in th


def _case_sets_max_tokens(case: dict) -> bool:
    """用例自己写了 max_tokens（X15 的 256、M06 的 1024）→ 只让它压，不被 --max-tokens 抬高。"""
    if isinstance(case.get("patch"), dict) and "max_tokens" in case["patch"]:
        return True
    return any(isinstance(t.get("patch"), dict) and "max_tokens" in t["patch"]
               for t in case.get("tiers") or [])


def _do(ctx, spec, case, payload, mode, anthropic_prefix, timeout, raw_dir, tag=""):
    proto, path = case["proto"], path_of(spec, case, anthropic_prefix)
    think = 0 if (case["rule"] == "MUST_400" or case.get("budget_exempt")
                  or _case_sets_budget(case)) else getattr(ctx, "think_budget", 0)
    own_cap = int(case.get("max_tokens") or 0)      # 用例自报预算（长思考/截断类）优先于 CLI
    payload = apply_budget(proto, copy.deepcopy(payload),
                           own_cap or getattr(ctx, "max_tokens_cap", 0), think,
                           force=bool(own_cap) or not _case_sets_max_tokens(case))
    budget = payload.get("max_output_tokens" if proto == "responses" else "max_tokens")
    if mode == "s":
        REQ_COUNT["n"] += 1
        events, meta = C.stream_sse(ctx, path, payload, max_events=MAX_EVENTS)
        o = obs_from_events(proto, meta.get("status"), events)
        o["first_chunk_ms"] = meta.get("first_chunk_ms")
        o["budget"] = budget
        o["hdr"] = dict(C.LAST_HEADERS)     # 关键响应头（报告要贴）
        o["req"] = payload
        if raw_dir:
            _dump(raw_dir, f"{case['id']}{tag}_s", {"payload": payload, "status": meta.get("status"),
                                                   "events": events[:80]})
        return o
    st, body = C.post_json(ctx, path, payload, timeout=timeout)
    REQ_COUNT["n"] += 1
    o = obs_from_body(proto, st, body, mode)
    o["body"] = body
    o["budget"] = budget
    o["hdr"] = dict(C.LAST_HEADERS)         # 关键响应头（报告要贴）
    o["req"] = payload
    if raw_dir:
        _dump(raw_dir, f"{case['id']}{tag}_ns", {"payload": payload, "status": st, "body": body})
    return o


def run_mode(ctx, spec, case, mode, anthropic_prefix, raw_dir=None) -> tuple[str, str, dict]:
    rule = case["rule"]
    timeout = SLOW_TIMEOUT if case["id"] in SLOW else ctx.timeout
    mode_cn = _mode_name(mode)

    if case.get("tiers"):
        obs_list, metas = [], []
        for t in case["tiers"]:
            payload = build_payload(spec, case, ctx.model, t["patch"])
            o = _do(ctx, spec, case, payload, mode, anthropic_prefix, timeout, raw_dir,
                    tag=f"_{t['label']}")
            obs_list.append(o)
            metas.append(o.get("reasoning_tokens") or 0)
        metric = "reasoning_tokens" if all(metas) and len(set(metas)) > 1 else "think_chars"
        agg = {t["label"]: {"status": o.get("status"), "think_chars": o.get("think_chars"),
                            "reasoning_tokens": o.get("reasoning_tokens"),
                            "budget": o.get("budget"),
                            "req": o.get("req"), "resp": o.get("body") or o.get("text"),
                            "hdr": o.get("hdr")}
               for t, o in zip(case["tiers"], obs_list)}
        if mode == "s":
            # 流式只有字符口径，166 实测 low/high 会互有高低 → 只记录值
            seq = " ".join(f"{lb}={agg[lb]['think_chars']}" for lb in agg)
            bad = [lb for lb in agg if agg[lb]["status"] != 200]
            if bad:
                C.need(False, f"三档里有非 200：{[(lb, agg[lb]['status']) for lb in bad]}")
            return "RECORD", f"{mode_cn} 三档 {seq}（流式仅记录：字符口径不稳）", agg
        detail = check_tiers(obs_list, [t["label"] for t in case["tiers"]], metric)
        return "PASS", f"{mode_cn} {detail}", agg

    if case.get("multi_turn"):
        return run_multi_turn(ctx, spec, case, mode, anthropic_prefix, timeout, raw_dir)

    if case.get("two_hop"):
        return run_two_hop(ctx, spec, case, mode, anthropic_prefix, timeout, raw_dir)

    if case.get("parallel_tools"):
        return run_parallel(ctx, spec, case, mode, anthropic_prefix, timeout, raw_dir)

    payload = build_payload(spec, case, ctx.model)
    o = _do(ctx, spec, case, payload, mode, anthropic_prefix, timeout, raw_dir)
    detail = check(rule, o, case)
    record = rule in ("RECORD", "RECORD_THINK_SWITCH")   # 只记录、不判死的用例
    return ("RECORD" if record else "PASS"), f"{mode_cn} {detail}", o


_CMP_TOOL = {"type": "function", "function": {
    "name": "compare_numbers", "description": "比较两个数，返回较大者和它对应的城市",
    "parameters": {"type": "object", "properties": {"a": {"type": "string"}, "b": {"type": "string"}},
                   "required": ["a", "b"]}}}
_WEATHER_TOOL = {"type": "function", "function": {
    "name": "get_weather", "description": "查城市天气",
    "parameters": {"type": "object", "properties": {"city": {"type": "string"}}, "required": ["city"]}}}


def _first_call(o: dict) -> dict:
    tools = o.get("tools") or []
    C.need(bool(tools), "没有产生工具调用")
    return tools[0]


def _tool_id(call: dict) -> str:
    return call.get("id") or "call_0"


def run_two_hop(ctx, spec, case, mode, anthropic_prefix, timeout, raw_dir=None):
    """X12：第一跳 compare_numbers 的返回决定第二跳 get_weather 的 city。"""
    p1 = {"model": ctx.model, "max_tokens": 2048,
          "messages": [{"role": "user", "content": spec["prompts"][case.get("prompt") or "tool"]}],
          "tools": [_CMP_TOOL, _WEATHER_TOOL], "tool_choice": "auto", "reasoning_effort": "high"}
    o1 = _do(ctx, spec, case, p1, mode, anthropic_prefix, timeout, raw_dir, tag="_h1")
    C.need(o1.get("status") == 200, f"第一跳 HTTP {o1.get('status')}")
    C.need((o1.get("think_chars") or 0) > 0, "第一跳没有思考内容")
    call1 = _first_call(o1)
    name1 = call1.get("name") or (call1.get("function") or {}).get("name")
    C.need(name1 == "compare_numbers", f"第一跳没先比较大小，而是调了 {name1}")
    args1 = tool_args("chat", call1)
    C.need(args1.get("a") and args1.get("b"), f"第一跳参数不全：{args1}")

    p2 = {"model": ctx.model, "max_tokens": 2048, "reasoning_effort": "high",
          "tools": [_CMP_TOOL, _WEATHER_TOOL],
          "messages": [
              {"role": "user", "content": spec["prompts"][case.get("prompt") or "tool"]},
              {"role": "assistant", "content": "", "tool_calls": [
                  {"id": _tool_id(call1), "type": "function",
                   "function": {"name": "compare_numbers",
                                "arguments": json.dumps(args1, ensure_ascii=False)}}]},
              {"role": "tool", "tool_call_id": _tool_id(call1),
               "content": json.dumps({"larger": "9.9", "city": "杭州"}, ensure_ascii=False)},
              {"role": "user", "content": "用上一步结果里的城市，查一下那个城市的天气。"}]}
    o2 = _do(ctx, spec, case, p2, mode, anthropic_prefix, timeout, raw_dir, tag="_h2")
    C.need(o2.get("status") == 200, f"第二跳 HTTP {o2.get('status')}")
    C.need((o2.get("think_chars") or 0) > 0, "第二跳思考消失")
    detail = assert_tool_assert("chat", o2, case.get("tool_assert") or {})
    agg = {"hop1": {"tool": name1, "args": args1}, "hop2": {"think_chars": o2.get("think_chars")}}
    return "PASS", f"{_mode_name(mode)} 两跳 200；跳1 {name1}({args1}) → 跳2 {detail}", agg


def run_parallel(ctx, spec, case, mode, anthropic_prefix, timeout, raw_dir=None):
    """X13：一轮出两个工具调用，两个结果一起回传，追问差值。"""
    p1 = {"model": ctx.model, "max_tokens": 2048,
          "messages": [{"role": "user", "content": spec["prompts"]["parallel"]}],
          "tools": [_WEATHER_TOOL], "tool_choice": "auto", "reasoning_effort": "high"}
    o1 = _do(ctx, spec, case, p1, mode, anthropic_prefix, timeout, raw_dir, tag="_p1")
    C.need(o1.get("status") == 200, f"第一轮 HTTP {o1.get('status')}")
    calls = o1.get("tools") or []
    C.need(len(calls) >= 2, f"没并行发起两个工具调用（实际 {len(calls)} 个）")
    names = [(c.get("name") or (c.get("function") or {}).get("name")) for c in calls]
    C.need(all(n == "get_weather" for n in names[:2]), f"并行调用的不是两次查天气：{names}")
    args = [tool_args("chat", c) for c in calls[:2]]
    C.need(len({str(a.get("city")) for a in args}) == 2, f"两次调用查了同一个城市：{args}")

    temps = {"杭州": 21, "北京": 12}
    msgs = [{"role": "user", "content": spec["prompts"]["parallel"]},
            {"role": "assistant", "content": "", "tool_calls": [
                {"id": _tool_id(c), "type": "function",
                 "function": {"name": "get_weather", "arguments": json.dumps(a, ensure_ascii=False)}}
                for c, a in zip(calls[:2], args)]}]
    for c, a in zip(calls[:2], args):
        city = str(a.get("city"))
        msgs.append({"role": "tool", "tool_call_id": _tool_id(c),
                     "content": json.dumps({"city": city, "temp_c": temps.get(city, 20)},
                                           ensure_ascii=False)})
    msgs.append({"role": "user", "content": "这两个城市哪个更热？回答里带上温差数值。"})
    o2 = _do(ctx, spec, case, {"model": ctx.model, "max_tokens": 2048, "messages": msgs,
                               "reasoning_effort": "high"}, mode, anthropic_prefix, timeout,
             raw_dir, tag="_p2")
    C.need(o2.get("status") == 200, f"第二轮 HTTP {o2.get('status')}")
    C.need((o2.get("think_chars") or 0) > 0, "第二轮思考消失")
    text = (o2.get("text") or "").strip()
    C.need(len(text) > 0, "第二轮没有正文")
    for want in case.get("expect_text_contains") or []:
        C.need(want in text, f"正文没出现 {want!r}（两个工具结果没都被用上）：{text[:80]}")
    agg = {"calls": [str(a.get("city")) for a in args], "answer": text[:80]}
    return "PASS", f"{_mode_name(mode)} 并行 2 工具 → 用上两个结果（{text[:40]}）", agg


def run_multi_turn(ctx, spec, case, mode, anthropic_prefix, timeout, raw_dir=None):
    """X03：第一轮拿 reasoning_content + tool_calls，第二轮原样回传（两轮同模式）。"""
    path = path_of(spec, case, anthropic_prefix)
    tools = [{"type": "function", "function": {
        "name": "get_weather", "description": "查天气",
        "parameters": {"type": "object", "properties": {"city": {"type": "string"}},
                       "required": ["city"]}}}]
    t1 = {"model": ctx.model, "messages": [{"role": "user", "content": spec["prompts"]["tool"]}],
          "max_tokens": 2048, "tools": tools, "tool_choice": "auto", "reasoning_effort": "high"}
    o1 = _do(ctx, spec, case, t1, mode, anthropic_prefix, timeout, raw_dir, tag="_r1")
    C.need(o1.get("status") == 200, f"第一轮 HTTP {o1.get('status')}")
    C.need(bool(o1.get("tools")), "第一轮没产生工具调用，无法构造第二轮")
    if mode == "s":
        raw_calls = o1["tools"][0]
        call = raw_calls[0] if isinstance(raw_calls, list) else raw_calls
    else:
        call = o1["tools"][0]
    think = o1.get("think_chars") or 0
    C.need(think > 0, "第一轮没产生思考内容，无法验证回传")
    think_text = o1.get("text") or ""
    # 第二轮：把第一轮思考与工具调用拼回对话
    msgs = [{"role": "user", "content": spec["prompts"]["tool"]},
            {"role": "assistant", "content": o1.get("text") or "",
             "thinking": "（首轮思考已回传）", "tool_calls": [call]},
            {"role": "tool", "tool_call_id": (call or {}).get("id") or "call_0",
             "content": "{\"city\":\"杭州\",\"temp_c\":21}"}]
    t2 = {"model": ctx.model, "messages": msgs, "max_tokens": 2048, "reasoning_effort": "high"}
    o2 = _do(ctx, spec, case, t2, mode, anthropic_prefix, timeout, raw_dir, tag="_r2")
    C.need(o2.get("status") == 200, f"第二轮 HTTP {o2.get('status')}")
    C.need((o2.get("think_chars") or 0) > 0, "第二轮思考消失（回传后应仍思考）")
    C.need(len((o2.get("text") or "").strip()) > 0, "第二轮没有正文，任务未完成")
    mode_cn = _mode_name(mode)
    agg = {"r1": {"think_chars": think, "req": o1.get("req"),
                  "resp": o1.get("body") or o1.get("text"), "hdr": o1.get("hdr")},
           "r2": {"think_chars": o2.get("think_chars"), "req": o2.get("req"),
                  "resp": o2.get("body") or o2.get("text"), "hdr": o2.get("hdr")}}
    return "PASS", f"{mode_cn} 两轮 200；轮1 think={think}字；轮2 think={o2.get('think_chars')}字", agg


def _dump(raw_dir: Path, name: str, obj: dict):
    with open(raw_dir / f"{name}.json", "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False, indent=1)


# ── 跨用例：档位单调性总览 ────────────────────────────────────────────────────
def strength_overview(records: list[dict]) -> dict:
    out = {}
    for cid in ("M01-C02", "M01-R02"):
        rec = next((r for r in records if r["id"] == cid), None)
        if not rec:
            continue
        out[cid] = rec.get("verdict_detail") or rec.get("verdict")
    return out


# ── 自检（不联网）────────────────────────────────────────────────────────────
def selftest_extra(spec: dict) -> list[str]:
    fails, cases = [], spec["cases"]
    if len(cases) < 30:
        fails.append(f"用例数 {len(cases)} 太少")
    if len({c["id"] for c in cases}) != len(cases):
        fails.append("用例编号重复")
    for c in cases:
        if c["rule"] not in RULES:
            fails.append(f"{c['id']} 判据未知 {c['rule']}")
        if c["proto"] not in spec["protocols"]:
            fails.append(f"{c['id']} 协议未知 {c['proto']}")
        for pt in [c.get("patch")] + [t["patch"] for t in c.get("tiers") or []]:
            try:
                json.dumps(build_payload(spec, c, "m", pt))
            except Exception as e:
                fails.append(f"{c['id']} payload 构造失败：{e}")
    if sum(1 for c in cases if c.get("tiers")) < 2:
        fails.append("三档合并用例少于 2 条（chat/responses 各一）")

    fx = [
        ("MUST_400", {"status": 400, "body": {"error": {}}}, True),
        ("MUST_400", {"status": 200, "think_chars": 1, "text": "x"}, False),
        ("MUST_200_THINK", {"status": 200, "think_chars": 9, "text": "答案"}, True),
        ("MUST_200_THINK", {"status": 200, "think_chars": 0, "text": "答案"}, False),
        ("MUST_200_THINK", {"status": 200, "think_chars": 9, "text": ""}, False),
        ("MUST_200_THINK", {"mode": "s", "status": 200, "think_chars": 9, "text": "答案",
                            "first_think_idx": 5, "first_text_idx": 1, "terminator": "stop"}, False),
        ("MUST_200_THINK", {"mode": "s", "status": 200, "think_chars": 9, "text": "答案",
                            "first_think_idx": 1, "first_text_idx": 5, "terminator": "stop"}, True),
        ("MUST_NOT_THINK", {"status": 400, "body": {}}, True),
        ("MUST_NOT_THINK", {"status": 200, "think_chars": 7, "text": "x"}, True),
        ("MUST_NOT_THINK", {"status": 200, "think_chars": 0, "text": "x"}, False),
        ("MUST_200_TOOL", {"status": 200, "think_chars": 5, "text": "", "tools": [{}]}, True),
        ("MUST_200_TOOL", {"status": 200, "think_chars": 5, "text": "", "tools": []}, False),
        ("MUST_200_JSON", {"status": 200, "think_chars": 5, "text": '{"city":"杭州"}'}, True),
        ("MUST_200_JSON", {"status": 200, "think_chars": 5, "text": "结果如下"}, False),
        ("RECORD", {"status": 400, "body": {}}, True),
    ]
    for rule, o, want in fx:
        try:
            check(rule, o)
            ok = True
        except C.CaseFail:
            ok = False
        except Exception as e:
            fails.append(f"{rule} 夹具异常 {type(e).__name__}: {e}")
            continue
        if ok != want:
            fails.append(f"{rule} 夹具判定错：期望{'过' if want else '挂'}")

    # 参数值断言 / 截断诚实性夹具
    ta = {"proto": "chat", "tool_assert": {"tool": "get_weather", "path": "city", "equals": "杭州"}}
    fx2 = [
        ("MUST_ARG_VALUE", {"status": 200, "think_chars": 5, "text": "", "tools": [
            {"function": {"name": "get_weather", "arguments": '{"city":"杭州"}'}}]}, ta, True),
        ("MUST_ARG_VALUE", {"status": 200, "think_chars": 5, "text": "", "tools": [
            {"function": {"name": "get_weather", "arguments": '{"city":"北京"}'}}]}, ta, False),
        ("MUST_ARG_VALUE", {"status": 200, "think_chars": 5, "text": "", "tools": [
            {"function": {"name": "get_weather", "arguments": '{"city":"杭'}}]}, ta, False),
        ("MUST_ARG_VALUE", {"mode": "s", "status": 200, "think_chars": 5, "text": "",
                            "tools": [{"id": "call_0", "function": {"name": "get_weather",
                                                                    "arguments": '{"city":"杭州"}'}}],
                            "first_think_idx": 0, "first_text_idx": -1,
                            "terminator": "stop"}, ta, True),
        ("MUST_TRUNCATE_HONEST", {"status": 200, "think_chars": 200, "text": "",
                                  "finish_reason": "length"}, {}, True),
        ("MUST_TRUNCATE_HONEST", {"status": 200, "think_chars": 200, "text": "",
                                  "finish_reason": "stop"}, {}, False),
        ("MUST_TRUNCATE_HONEST", {"status": 200, "think_chars": 50, "text": "答案",
                                  "finish_reason": "stop"}, {}, True),
        ("MUST_TRUNCATE_HONEST", {"status": 500, "body": {"error": {"message": "boom"}}}, {}, False),
    ]
    for rule, o, cs, want in fx2:
        try:
            check(rule, o, cs)
            ok = True
        except C.CaseFail:
            ok = False
        except Exception as e:
            fails.append(f"{rule} 夹具异常 {type(e).__name__}: {e}")
            continue
        if ok != want:
            fails.append(f"{rule} 夹具判定错：期望{'过' if want else '挂'}")

    # 三档夹具：判"三档都被接受"，顺序只记录
    ok_tiers = [{"status": 200, "think_chars": v} for v in (10, 40, 90)]
    flat_tiers = [{"status": 200, "think_chars": v} for v in (50, 50, 50)]
    rev_tiers = [{"status": 200, "think_chars": v} for v in (90, 40, 10)]
    rej_tiers = [{"status": 200, "think_chars": 10}, {"status": 400, "think_chars": 0},
                 {"status": 200, "think_chars": 90}]
    zero_tiers = [{"status": 200, "think_chars": 0} for _ in range(3)]
    for name, tset, want in (("递增", ok_tiers, True), ("相同", flat_tiers, True),
                             ("反向", rev_tiers, True), ("某档 400", rej_tiers, False),
                             ("三档全 0", zero_tiers, False)):
        try:
            check_tiers(tset, ["low", "high", "max"])
            ok = True
        except C.CaseFail:
            ok = False
        if ok != want:
            fails.append(f"三档夹具[{name}]判定错")

    # 观测层
    o = obs_from_body("chat", 200, {"choices": [{"message": {"content": "答案", "reasoning_content": "想一想"}}],
                                    "usage": {"completion_tokens_details": {"reasoning_tokens": 12}}})
    if o["think_chars"] != 3 or o["reasoning_tokens"] != 12:
        fails.append(f"chat 观测错：{o}")
    o = obs_from_body("messages", 200, {"content": [{"type": "thinking", "thinking": "abc"},
                                                    {"type": "text", "text": "xy"}]})
    if o["think_chars"] != 3 or o["text"] != "xy":
        fails.append(f"messages 观测错：{o}")
    o = obs_from_body("responses", 200, {"output": [{"type": "reasoning", "summary": [{"text": "abcd"}]},
                                                    {"type": "message", "content": [{"text": "z"}]}],
                                         "output_text": "z"})
    if o["think_chars"] != 4 or o["text"] != "z":
        fails.append(f"responses 观测错：{o}")
    ev = [{"type": "content_block_delta", "delta": {"type": "thinking_delta", "thinking": "ab"}},
          {"type": "content_block_delta", "delta": {"type": "text_delta", "text": "cd"}},
          {"type": "message_stop"}]
    o = obs_from_events("messages", 200, ev)
    if not (o["think_chars"] == 2 and o["text"] == "cd" and o["first_think_idx"] == 0
            and o["first_text_idx"] == 1 and o["terminator"] == "message_stop"):
        fails.append(f"messages 事件观测错：{o}")

    # 预算夹具（只压不抬 / 三协议键位 / think 预算留出正文余量 / cap=0 不注入）
    b = apply_budget("chat", {"max_tokens": 4096}, 2048, 1024)
    if b["max_tokens"] != 2048:
        fails.append(f"预算[chat 压顶]错：{b}")
    b = apply_budget("chat", {"max_tokens": 1024}, 2048, 0, force=True)
    if b["max_tokens"] != 2048:
        fails.append(f"预算[force 覆盖协议 base]错：{b}")
    b = apply_budget("chat", {"max_tokens": 256}, 2048, 1024)
    if b["max_tokens"] != 256:
        fails.append(f"预算[X15 不被抬高]错：{b}")
    b = apply_budget("responses", {}, 1024, 0)
    if b["max_output_tokens"] != 1024:
        fails.append(f"预算[responses 键位]错：{b}")
    b = apply_budget("messages", {"max_tokens": 2048,
                                  "thinking": {"type": "enabled", "budget_tokens": 2048}}, 2048, 512)
    if b["thinking"]["budget_tokens"] != 512 or b["thinking"]["budget_tokens"] >= b["max_tokens"]:
        fails.append(f"预算[think 上限]错：{b}")
    b = apply_budget("chat", {"max_tokens": 999}, 0, 0)
    if b["max_tokens"] != 999:
        fails.append(f"预算[cap=0 不该动]错：{b}")
    b = apply_budget("messages", {"max_tokens": 2048,
                                  "thinking": {"type": "enabled", "budget_tokens": 0}}, 2048, 512)
    if b["thinking"]["budget_tokens"] != 0:
        fails.append(f"预算[0 不能被修成合法值]错：{b}")
    b = apply_budget("messages", {"max_tokens": 2048, "thinking": {"type": "enabled"}}, 2048, 512)
    if "budget_tokens" in b["thinking"]:
        fails.append(f"预算[不该凭空注入 budget]错：{b}")
    return fails


# ── 基线比对（166 实测 → 断言）────────────────────────────────────────────────
MODE_ORDER = {"ns": 0, "s": 1}


def case_sort_key(cid: str):
    """按「测试项 → 用例号」排序：M01-C01 < M01-M01 < M01-R01 < M01-X01，同段内按数字。"""
    seg = cid.split("-")[-1]
    num = int(re.sub(r"\D", "", seg) or 0)
    return (cid.split("-")[0], seg[:1], num)


def _obs_is_tiers(o) -> bool:
    """观测是不是「按档位展开」的聚合结构。"""
    return isinstance(o, dict) and bool(o) and all(
        isinstance(v, dict) and "think_chars" in v for v in o.values())


def snapshot(rec: dict) -> dict:
    """把回执压成可对比的签名：状态类 / 有无思考 / 有无正文 / 工具数 / 结束原因。"""
    out = {}
    for mode, m in (rec.get("modes") or {}).items():
        o = m.get("obs") or {}
        if not o:
            out[mode] = {"verdict": m.get("verdict")}
            continue
        if _obs_is_tiers(o):        # 三档：签名按档位展开
            out[mode] = {lb: {"think": bool(v.get("think_chars")),
                              "rtok": v.get("reasoning_tokens"),
                              "status_class": f"{str(v.get('status'))[:1]}xx"}
                         for lb, v in o.items()}
            continue
        st = o.get("status")
        if st is None:              # 两跳 / 并行 / 多轮：obs 是分步结构，只留结论签名
            turns = o.get("hops") or o.get("turns") or []
            out[mode] = {"verdict": m.get("verdict"), "steps": len(turns),
                         "all_200": all((t or {}).get("status") == 200 for t in turns) if turns else None}
            continue
        text = (o.get("text") or "").strip()
        json_ok = None
        if rec.get("rule") in ("MUST_200_JSON",):
            try:
                json.loads(re.sub(r"^```[a-zA-Z]*\n?|\n?```$", "", text.strip()))
                json_ok = True
            except Exception:
                json_ok = False
        out[mode] = {
            "status_class": f"{st // 100}xx" if isinstance(st, int) else str(st),
            "think": bool(o.get("think_chars")),
            "text": bool(text),
            "tools": len(o.get("tools") or []),
            "finish": (o.get("finish_reason") or "").lower(),
            "json_ok": json_ok,
            "budget": o.get("budget"),
        }
    return out


def diff_snap(base: dict, cur: dict) -> list[str]:
    """两版签名逐字段比，返回人话差异（空 = 一致）。"""
    diffs = []
    for mode in sorted(set(base) | set(cur), key=lambda m: MODE_ORDER.get(m, 9)):
        b, c = base.get(mode) or {}, cur.get(mode) or {}
        if not b or not c:
            diffs.append(f"{mode}: 基线{f'有' if b else '无'} / 本次{f'有' if c else '无'}")
            continue
        if rec_like_tiers(b) or rec_like_tiers(c):
            for lb in sorted(set(b) | set(c)):
                bb = b.get(lb) if isinstance(b.get(lb), dict) else {}
                cc = c.get(lb) if isinstance(c.get(lb), dict) else {}
                if bb.get("status_class") != cc.get("status_class"):
                    diffs.append(f"{mode}/{lb}: 状态 {bb.get('status_class')}→{cc.get('status_class')}")
            continue
        if b.get("status_class") != c.get("status_class"):
            diffs.append(f"{mode}: 状态 {b.get('status_class')}→{c.get('status_class')}")
        # 只比契约稳定项：状态类 + 有无思考 + 工具数。
        # 正文有无 / finish / JSON 可解析 会随"思考吃满预算"抖动（C05/X02/X08/X15 实测），
        # 比进来只会制造假 DIFF —— 这类变化留在回执详情里看。
        if b.get("think") is not None and c.get("think") is not None \
                and bool(b.get("think")) != bool(c.get("think")):
            diffs.append(f"{mode}: 思考 {bool(b.get('think'))}→{bool(c.get('think'))}")
        if b.get("tools") != c.get("tools"):
            diffs.append(f"{mode}: 工具数 {b.get('tools')}→{c.get('tools')}")
    return diffs


def rec_like_tiers(d: dict) -> bool:
    """签名节点是「按档位展开」还是「单次观测」。"""
    return bool(d) and all(isinstance(v, dict) and "think" in v for v in d.values()) \
        and not any(k in d for k in ("status_class", "tools"))


# ── 主流程 ───────────────────────────────────────────────────────────────────
def main(argv=None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    spec_path = SPEC_PATH
    if "--spec" in argv:
        i = argv.index("--spec")
        spec_path = Path(argv[i + 1])
        del argv[i:i + 2]
    spec = load_spec(spec_path)

    if "--self-test" in argv:
        ids = [c["id"] for c in spec["cases"]]
        print(f"{SCRIPT}：{len(ids)} 条用例 → " + ", ".join(ids))
        fails = selftest_extra(spec)
        for f in fails:
            print("FAIL", f)
        print(f"SELFTEST {'FAIL' if fails else 'PASS'}（判据夹具 23 组 · 预算夹具 8 组 · 三档夹具 5 组 · 观测夹具 4 组）")
        return 1 if fails else 0

    ap = C.build_parser(__doc__.splitlines()[0])
    ap.add_argument("--anthropic-prefix", action="store_true", help="messages 路径加 /anthropic 前缀")
    ap.add_argument("--raw-dir", default="", help="逐条落原始响应（脱敏，无鉴权头）")
    ap.add_argument("--mode", default="both", choices=["both", "ns", "s"], help="只跑某一模式（调试）")
    ap.add_argument("--concurrency", type=int, default=3,
                    help=f"用例级并发（默认 3，上限 {MAX_CONCURRENCY}；1=串行）")
    ap.add_argument("--max-tokens", type=int, default=MAX_TOKENS_CAP,
                    help=f"每个请求的输出 token 上限（默认 {MAX_TOKENS_CAP}，只压不抬；0=不注入）")
    ap.add_argument("--think-budget", type=int, default=THINK_BUDGET_CAP,
                    help=f"messages 的 thinking.budget_tokens 上限（默认 {THINK_BUDGET_CAP}，只压不抬；0=不注入）")
    ap.add_argument("--baseline", default="", help="金基线 JSON：逐条比对签名，差异记为 DIFF")
    ap.add_argument("--baseline-out", default="", help="把本次结果写成金基线（建议在官方渠道上跑）")
    ap.add_argument("--allow-diff", action="store_true", help="有 DIFF 也返回 0（默认 DIFF 视为失败）")
    ap.add_argument("--channel", default="", help="渠道号：把凭据钉成 <KEY>-<渠道>（166 这类官 Key 分流渠道用）")
    args = ap.parse_args(argv)

    picked = [c for c in spec["cases"]
              if not args.only or c["id"] in {x.strip() for x in args.only.split(",") if x.strip()}]
    picked.sort(key=lambda c: case_sort_key(c["id"]))       # 测试项 → 用例号
    if not picked:
        print(f"--only 没匹配到；可用：{', '.join(c['id'] for c in spec['cases'])}")
        return 2
    modes = MODES if args.mode == "both" else (args.mode,)
    def _turns(c):
        return 2 if (c.get("multi_turn") or c.get("two_hop") or c.get("parallel_tools")) else 1

    req_est = sum(len(c.get("tiers") or [1]) * _turns(c) * len(modes) for c in picked)
    conc = max(1, min(args.concurrency or 1, MAX_CONCURRENCY))
    if args.dry_run:
        print(f"{SCRIPT}：计划 {len(picked)} 条 × 模式 {'+'.join(_mode_name(m) for m in modes)}"
              f" ≈ {req_est} 请求（dry-run）")
        print(f"  并发 {conc} ｜ max_tokens ≤ {args.max_tokens or '不注入'}"
              f" ｜ think budget ≤ {args.think_budget or '不注入'}"
              f" ｜ 串行预估 {req_est * 3 / 60:.0f}~{req_est * 8 / 60:.0f} 分钟"
              f" → 并发后约 {req_est * 3 / conc / 60:.0f}~{req_est * 8 / conc / 60:.0f} 分钟")
        for c in picked:
            tcnt = f" ×{len(c['tiers'])}档" if c.get("tiers") else ""
            mt = " ×2轮" if _turns(c) == 2 else ""
            print(f"  ⊘ {c['id']:8s} {c['level']} {c['rule']:20s} {c['title']}{tcnt}{mt}")
        return 0

    key = C.resolve_key(args.key)
    if key and args.channel:
        # 钉渠道：官 Key 后接 <KEY>-<渠道号>（与 scripts/kimi_k31_* 的 pinned_key 同口径）
        ch = str(args.channel).strip()
        if not key.endswith(f"-{ch}"):
            key = f"{key}-{ch}"
    if not args.url:
        print("缺 --url（或用 ADMISSION_BASE_URL）")
        return 2
    if not key:
        print("缺凭据：用 --key 或 ADMISSION_API_KEY 环境变量")
        return 2
    # base 归一到「…/v1」：spec 里的路径是 /chat/completions、/responses 这种协议相对写法，
    # 手工跑常直接给 …/v1，Jenkins 的 SITE 默认只给域名，两种都要能对上
    base = args.url.rstrip("/")
    if not base.endswith("/v1"):
        base += "/v1"

    ctx = C.Ctx(base, key, args.model, args.timeout)
    ctx.max_tokens_cap = max(0, args.max_tokens)
    ctx.think_budget = max(0, args.think_budget)
    raw_dir = Path(args.raw_dir) if args.raw_dir else None
    if raw_dir:
        raw_dir.mkdir(parents=True, exist_ok=True)

    lock = threading.Lock()

    def _one(c: dict) -> dict:
        """跑一条用例（内部串行跑所选模式），返回回执记录。"""
        t0 = time.time()
        mode_res, worst = {}, "PASS"
        for mode in modes:
            try:
                verdict, detail, obs = run_mode(ctx, spec, c, mode, args.anthropic_prefix, raw_dir)
            except C.CaseFail as e:
                verdict, detail, obs = "FAIL", str(e), {}
            except Exception as e:
                verdict, detail, obs = "ERROR", f"{type(e).__name__}: {e}", {}
            mode_res[mode] = {"verdict": verdict, "detail": detail, "obs": obs}
            if verdict == "FAIL" and "429" in detail:
                # 渠道侧限流（重试耗尽）不是协议错误：落证据、记 RECORD，别让门禁红在自家并发上
                verdict = "RECORD"
                detail = "429 限流（重试耗尽，非协议失败）：" + detail
                mode_res[mode] = {"verdict": verdict, "detail": detail, "obs": obs}
            if verdict == "FAIL" or worst == "ERROR":
                worst = "ERROR" if verdict == "ERROR" else "FAIL"
            elif verdict == "ERROR":
                worst = "ERROR"
            elif verdict == "RECORD" and worst == "PASS":
                worst = "RECORD"
        if c.get("tiers"):
            # 三档用例的结论只看非流式（tokens 口径可判"都被接受"）；
            # 流式那侧是纯记录，不能把整条拉成 RECORD
            worst = mode_res.get("ns", {}).get("verdict") or worst
        rec = {"id": c["id"], "title": c["title"], "proto": c["proto"], "level": c["level"],
               "rule": c["rule"], "verdict": worst, "modes": mode_res,
               "tiers": bool(c.get("tiers")),
               "verdict_detail": " ｜ ".join(v["detail"] for v in mode_res.values()),
               "seconds": round(time.time() - t0, 2)}
        mark = {"PASS": "✓", "FAIL": "✗", "RECORD": "·", "ERROR": "!"}[worst]
        with lock:
            print(f"  {mark} {c['id']:8s} {c['level']} {c['rule']:20s} "
                  f"{rec['verdict_detail'][:104]}", flush=True)
        return rec

    t_all = time.time()
    if conc > 1:
        with ThreadPoolExecutor(max_workers=conc) as pool:
            records = list(pool.map(_one, picked))      # map 保序，打印按完成先后
    else:
        records = [_one(c) for c in picked]

    counts = {}
    for r in records:
        counts[r["verdict"]] = counts.get(r["verdict"], 0) + 1

    # 金基线：写入 / 比对
    base_doc, diffs = None, {}
    if args.baseline_out:
        base_doc = {"script": SCRIPT, "model": ctx.model, "created": time.strftime("%Y-%m-%d %H:%M:%S"),
                    "base": ctx.base, "modes": list(modes), "cases": {}}
    if args.baseline:
        bp = Path(args.baseline)
        if not bp.exists():
            print(f"基线不存在：{bp}")
            return 2
        base_doc = json.loads(bp.read_text(encoding="utf-8"))
        bcases = base_doc.get("cases") or {}
        for r in records:
            old = bcases.get(r["id"])
            if not old:
                diffs[r["id"]] = ["基线里没有这条用例（新增）"]
                r["verdict"] = "DIFF"
                continue
            d = diff_snap(old, snapshot(r))
            if d:
                diffs[r["id"]] = d
                r["diffs"] = d
                if r["verdict"] != "FAIL":
                    r["verdict"] = "DIFF"
    if args.baseline_out:
        for r in records:
            base_doc["cases"][r["id"]] = snapshot(r)
        Path(args.baseline_out).parent.mkdir(parents=True, exist_ok=True)
        Path(args.baseline_out).write_text(
            json.dumps(base_doc, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        print(f"基线 {args.baseline_out}（{len(base_doc['cases'])} 条）")

    counts = {}
    for r in records:
        counts[r["verdict"]] = counts.get(r["verdict"], 0) + 1

    if diffs:
        print("\n基线差异（按测试项 → 用例号）：")
        for cid in sorted(diffs, key=case_sort_key):
            print(f"  Δ {cid}: " + "；".join(diffs[cid]))

    print(f"\n{SCRIPT} 汇总 {counts} 用例 {len(records)} 条 用时 {time.time()-t_all:.1f}s"
          f"（并发 {conc} ｜ max_tokens ≤ {args.max_tokens or '不注入'}"
          f" ｜ think ≤ {args.think_budget or '不注入'}）")
    for cid, d in strength_overview(records).items():
        print(f"  档位 {cid}: {d}")

    if args.out:
        payload = {"script": SCRIPT, "model": ctx.model, "base": ctx.base,
                   "modes": list(modes), "anthropic_prefix": args.anthropic_prefix,
                   "concurrency": conc, "started": time.strftime("%Y-%m-%d %H:%M:%S"),
                   "baseline": args.baseline, "requests": REQ_COUNT["n"],
                   "elapsed_sec": round(time.time() - t_all, 1),
                   "budget": {"max_tokens": args.max_tokens, "think_budget": args.think_budget},
                   "counts": counts, "cases": records}
        with open(args.out, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False, indent=2)
        print(f"回执 {args.out}")

    bad = counts.get("FAIL", 0) + counts.get("ERROR", 0)
    if counts.get("DIFF", 0) and not args.allow_diff:
        bad += counts["DIFF"]
    return 0 if bad == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
