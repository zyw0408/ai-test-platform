#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""A3 多轮对话 · 准入补测（原仓库只有 1 条，且只验了历史回传）

官方口径：messages 里回传 assistant 历史即多轮；超窗应报错而不是静默丢弃。
准入断言：
  A3-01 三轮内能记住首轮给的口令
  A3-02 历史里 assistant 角色顺序错乱时，应明确报错（而不是硬着头皮续写）
  A3-03 超窗历史必须 4xx/4xx-like，不能 200 之后悄悄截断

    python admission_suite/a3_multi_turn.py --url <GW>/v1 --model <MODEL> --dry-run
"""

from __future__ import annotations

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from _common import CaseFail, msg, need, post_json, text_of  # noqa: E402
from _common import run  # noqa: E402

CODE = "ZEBRA-42"


def _chat(ctx, messages, **kw):
    payload = {"model": ctx.model, "messages": messages, "max_tokens": 128, **kw}
    st, body = post_json(ctx, "/chat/completions", payload)
    need(st == 200, f"HTTP {st}: {str(body)[:220]}")
    need(isinstance(body, dict), f"响应不是 JSON：{str(body)[:160]}")
    return body


def a3_01(ctx):
    r1 = _chat(ctx, [msg("user", f"记住这个口令：{CODE}。只需回复 OK，不要解释。")])
    a1 = text_of(r1)
    r2 = _chat(ctx, [
        msg("user", f"记住这个口令：{CODE}。只需回复 OK，不要解释。"),
        msg("assistant", a1 or "OK"),
        msg("user", "口令是什么？只回口令本身。"),
    ])
    a2 = text_of(r2)
    need(CODE in a2, f"第二轮没记住口令，回答={a2[:120]!r}")
    r3 = _chat(ctx, [
        msg("user", "记一个词：灯笼。"),
        msg("assistant", "好的。"),
        msg("user", "再记一个词：铁锹。"),
        msg("assistant", "好的。"),
        msg("user", "把刚才两个词按顺序说出来，用顿号隔开。"),
    ])
    a3 = text_of(r3)
    need("灯笼" in a3 and "铁锹" in a3, f"多轮记忆断档，回答={a3[:120]!r}")
    return "两段多轮都记住了上下文"


def a3_02(ctx):
    # 首条就是 assistant：多数实现应拒绝，放行说明消息校验缺失
    payload = {"model": ctx.model, "max_tokens": 32,
               "messages": [msg("assistant", "我先说一句。"), msg("user", "继续。")]}
    st, body = post_json(ctx, "/chat/completions", payload)
    if st == 200:
        raise CaseFail("首条为 assistant 也放行了：消息角色校验缺失（官方消息序列以 user 起头）")
    need(400 <= st < 500, f"期望 4xx，实得 {st}: {str(body)[:160]}")
    return f"按预期拒绝：HTTP {st}"


def a3_03(ctx):
    # 用超长历史逼近窗口上限，期望明确报错而不是静默截断
    filler = "上下文占位。" * 40000            # 约 24 万字，超过 1M token 的一半以上
    st, body = post_json(ctx, "/chat/completions", {
        "model": ctx.model, "max_tokens": 32,
        "messages": [msg("user", filler), msg("assistant", "收到。"), msg("user", "回一个字：好")],
    }, )
    if st == 200:
        raise CaseFail("超长历史返回 200：需要确认是否静默截断（对比回答是否只用到尾部内容）")
    need(400 <= st < 500, f"期望 4xx，实得 {st}: {str(body)[:160]}")
    return f"按预期拒绝：HTTP {st}"


CASES = [
    ("A3-01", "三轮内记住首轮口令", a3_01),
    ("A3-02", "首条 assistant 应被拒", a3_02),
    ("A3-03", "超长历史应报错不静默截断", a3_03),
]

if __name__ == "__main__":
    sys.exit(run("A3 多轮对话", CASES))
