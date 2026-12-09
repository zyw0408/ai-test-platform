#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""C6 网页抓取端点 /v1/tools/fetch · 准入补测（原仓库 0 用例）

官方口径：POST /v1/tools/fetch，入参 url，返回抽好的网页正文。
中转站常见破法：端点直接 404、或者把原始 HTML 原样吐回来（没抽正文）、
非法 URL 返回 200 空串（前端看到"成功"其实是空的）。

准入断言：
  C6-01 合法 URL 返回 200 且正文长度 > 200，且不含 <html 原始标签
  C6-02 非法 URL（不存在的域名）必须 4xx，不能 200 空串
  C6-03 缺 url 字段必须 4xx（参数校验）

    python admission_suite/c6_web_fetch.py --url <GW>/v1 --model <MODEL> --dry-run
"""

from __future__ import annotations

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from _common import CaseFail, need, post_json  # noqa: E402
from _common import run  # noqa: E402

GOOD = "https://platform.kimi.com/docs/features"
BAD = "https://this-domain-does-not-exist-8f3a2.example/"


def _content_of(body) -> str:
    if isinstance(body, dict):
        for k in ("content", "text", "markdown", "body"):
            v = body.get(k)
            if isinstance(v, str):
                return v
        data = body.get("data")
        if isinstance(data, dict):
            return _content_of(data)
    return ""


def c6_01(ctx):
    st, body = post_json(ctx, "/tools/fetch", {"url": GOOD})
    need(st == 200, f"抓取失败 HTTP {st}: {str(body)[:200]}")
    text = _content_of(body)
    need(len(text) > 200, f"正文过短（{len(text)} 字）：可能只返回了元信息或空串")
    head = text[:400].lower()
    need("<html" not in head and "<!doctype" not in head,
         "返回的是原始 HTML 而不是抽好的正文：中转站没做抽取")
    return f"正文 {len(text)} 字"


def c6_02(ctx):
    st, body = post_json(ctx, "/tools/fetch", {"url": BAD})
    if st == 200:
        text = _content_of(body)
        raise CaseFail(f"不存在的域名也返回 200（正文 {len(text)} 字）：错误没有冒泡")
    need(400 <= st < 500, f"期望 4xx，实得 {st}: {str(body)[:160]}")
    return f"按预期拒绝：HTTP {st}"


def c6_03(ctx):
    st, body = post_json(ctx, "/tools/fetch", {})
    if st == 200:
        raise CaseFail("缺 url 字段也返回 200：参数校验缺失")
    need(400 <= st < 500, f"期望 4xx，实得 {st}: {str(body)[:160]}")
    return f"按预期拒绝：HTTP {st}"


CASES = [
    ("C6-01", "合法 URL 返回抽好的正文", c6_01),
    ("C6-02", "不存在域名应 4xx", c6_02),
    ("C6-03", "缺 url 应 4xx", c6_03),
]

if __name__ == "__main__":
    sys.exit(run("C6 网页抓取", CASES))
