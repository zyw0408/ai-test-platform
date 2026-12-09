#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""C4 官方内置工具 · 准入补测（原仓库 0 用例）

官方口径：内置工具由服务端托管执行（如 $web_search），客户端只声明、不实现。
中转站最常见的破法是：把 builtin 声明当普通 function 转给上游、或直接丢弃。

准入断言：
  C4-01 声明 builtin 后请求被接受，且能拿到工具调用（或服务端直接给出结果）
  C4-02 声明不存在的 builtin 名，必须 4xx（放行说明参数没校验）
  C4-03 tool_choice=none 时不得出现 tool_calls

注意：官方 builtin 名称随版本变化，用 --builtin 覆盖，默认 $web_search。

    python admission_suite/c4_builtin_tools.py --url <GW>/v1 --model <MODEL> --dry-run
"""

from __future__ import annotations

import argparse
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from _common import CaseFail, msg, need, post_json  # noqa: E402
from _common import run  # noqa: E402

BUILTIN = "$web_search"


def _tools(name: str):
    return [{"type": "builtin_function", "function": {"name": name}}]


def _post(ctx, payload):
    st, body = post_json(ctx, "/chat/completions", payload)
    return st, body


def c4_01(ctx):
    st, body = _post(ctx, {
        "model": ctx.model, "max_tokens": 256,
        "messages": [msg("user", "用一句话说明今天的汇率新闻要点。")],
        "tools": _tools(BUILTIN),
    })
    need(st == 200, f"声明 builtin 被拒：HTTP {st} {str(body)[:220]}")
    need(isinstance(body, dict), f"响应不是 JSON：{str(body)[:160]}")
    ch = (body.get("choices") or [{}])[0]
    msgd = ch.get("message") or {}
    calls = msgd.get("tool_calls") or []
    if calls:
        types = {c.get("type") for c in calls}
        need(any(t and "builtin" in str(t) for t in types),
             f"tool_calls 存在但类型不是 builtin，说明被降级成普通函数：types={types}")
        return f"返回 {len(calls)} 个 builtin 工具调用"
    need(bool(msgd.get("content")), "既没有 tool_calls 也没有正文：builtin 声明被丢弃")
    return "服务端直接给出结果（无 tool_calls，可接受）"


def c4_02(ctx):
    st, body = _post(ctx, {
        "model": ctx.model, "max_tokens": 64,
        "messages": [msg("user", "你好")],
        "tools": _tools("$definitely_not_a_tool"),
    })
    if st == 200:
        raise CaseFail("不存在的 builtin 名也放行：内置工具名完全没有校验")
    need(400 <= st < 500, f"期望 4xx，实得 {st}: {str(body)[:160]}")
    return f"按预期拒绝：HTTP {st}"


def c4_03(ctx):
    st, body = _post(ctx, {
        "model": ctx.model, "max_tokens": 128,
        "messages": [msg("user", "今天有什么新闻？")],
        "tools": _tools(BUILTIN),
        "tool_choice": "none",
    })
    need(st == 200, f"HTTP {st}: {str(body)[:200]}")
    calls = ((body.get("choices") or [{}])[0].get("message") or {}).get("tool_calls") or []
    need(not calls, f"tool_choice=none 仍返回 {len(calls)} 个工具调用：约束失效")
    return "tool_choice=none 生效，无工具调用"


CASES = [
    ("C4-01", "声明 builtin 能拿到内置工具调用", c4_01),
    ("C4-02", "非法 builtin 名应 4xx", c4_02),
    ("C4-03", "tool_choice=none 抑制内置工具", c4_03),
]

if __name__ == "__main__":
    sys.exit(run("C4 官方内置工具", CASES))
