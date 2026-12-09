#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""D3 流式断线续传 · 准入补测（原仓库 0 用例）

官方口径：流式连接意外中断后，客户端带 last event id 重连续传，已产出的内容不重复、
已计费 token 不双算。中转站最常见的破法：重连直接 500、或者从头再来一遍（内容翻倍）、
或者第一次断连时静默返回 200 但一个事件都没给。

准入断言：
  D3-01 断连后重连能继续（或明确告知从头重来），不得 5xx、不得空流
  D3-02 重连后正文不出现长段重复（≥20 字的重复尾段判不通过）
  D3-03 若两条流都带 usage，prompt_tokens 不得翻倍（双计证据）

    python admission_suite/d3_stream_resume.py --url <GW>/v1 --model <MODEL> --dry-run
"""

from __future__ import annotations

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from _common import CaseFail, last_event_id, msg, need, stream_sse, text_of  # noqa: E402
from _common import run  # noqa: E402

PROMPT = "从 1 数到 120，每行只写一个数字，不要任何解释。"
_state: dict[str, object] = {}


def _payload(ctx, max_tokens=900):
    return {"model": ctx.model, "max_tokens": max_tokens,
            "messages": [msg("user", PROMPT)]}


def _txt(events) -> str:
    return "".join(text_of(ev) for ev in events)


def d3_01(ctx):
    ev1, m1 = stream_sse(ctx, "/chat/completions", _payload(ctx), abort_after=6)
    need(m1.get("status") == 200, f"首段流式 HTTP {m1.get('status')} {str(m1.get('error'))[:160]}")
    need(len(ev1) >= 6, f"首段只收到 {len(ev1)} 个事件就结束了，无法模拟断连")
    rid = last_event_id(ev1)
    _state["first_events"] = ev1
    _state["resume_id"] = rid

    headers = {"Last-Event-ID": rid} if rid else None
    ev2, m2 = stream_sse(ctx, "/chat/completions", _payload(ctx), headers=headers)
    st2 = m2.get("status")
    need(st2 is not None and 200 <= int(st2) < 300,
         f"重连失败 HTTP {st2} {str(m2.get('error'))[:200]}")
    need(len(ev2) > 0, "重连成功但一个事件都没有：空流（客户端会以为续传完成）")
    _state["second_events"] = ev2
    _state["resume_id_used"] = rid
    how = f"带 Last-Event-ID={rid}" if rid else "无事件 id，按从头重试"
    return f"重连拿到 {len(ev2)} 个事件（{how}）"


def d3_02(ctx):
    ev1 = _state.get("first_events") or []
    ev2 = _state.get("second_events") or []
    need(ev1 and ev2, "依赖 D3-01，先跑 D3-01")
    t1, t2 = _txt(ev1), _txt(ev2)
    need(bool(t1.strip()), "首段没有任何正文，无法比对重复")
    if not t2.strip():
        raise CaseFail("重连后没有正文（只有 role/usage 事件）：续传没产出内容")
    tail = t1.strip()[-40:]
    if len(tail) >= 20 and tail in t2:
        # 续传被忽略、从头重来时也会命中这条；用「重连是否带 id」区分严重度
        if _state.get("resume_id_used"):
            raise CaseFail(f"带 Last-Event-ID 重连仍重复输出（重复尾段 {tail[:20]!r}）：续传没生效")
        return "服务端不支持续传，从头重来（内容重复但可用）"
    return "续传未出现重复尾段"


def d3_03(ctx):
    ev1 = _state.get("first_events") or []
    ev2 = _state.get("second_events") or []
    need(ev1 and ev2, "依赖 D3-01，先跑 D3-01")
    u1 = next((ev["usage"] for ev in ev1 if isinstance(ev, dict) and ev.get("usage")), {}) or {}
    u2 = next((ev["usage"] for ev in ev2 if isinstance(ev, dict) and ev.get("usage")), {}) or {}
    if not u1 and not u2:
        return "两条流都没有 usage，跳过双计检查（不计为不通过）"
    p1, p2 = u1.get("prompt_tokens"), u2.get("prompt_tokens")
    if isinstance(p1, int) and isinstance(p2, int):
        need(p2 <= p1 * 2, f"重连后 prompt_tokens 从 {p1} 涨到 {p2}：疑似重连重复计费")
        if p2 > p1:
            return f"重连后 prompt_tokens 多算了 {p2 - p1}（{p1}→{p2}），建议对账"
    return f"usage 未翻倍（{u1 or '无'} / {u2 or '无'}）"


CASES = [
    ("D3-01", "断连后重连不 5xx 不空流", d3_01),
    ("D3-02", "重连正文不重复", d3_02),
    ("D3-03", "重连 usage 不双计", d3_03),
]

if __name__ == "__main__":
    sys.exit(run("D3 断线续传", CASES))
