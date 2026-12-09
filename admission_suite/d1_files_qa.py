#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""D1 文件问答 Files · 准入补测（原仓库只有 1 条，且没验删除后失效）

官方口径：POST /v1/files 上传拿 file_id，之后在请求里引用；删除后不可再引用。
中转站常见破法：上传成功但 file_id 拿到上游就丢、引用时 500、删除不生效。

准入断言：
  D1-01 上传返回 id，且 GET /files/{id} 能查回
  D1-02 文件内容能被模型读到（回答里出现文件内口令）
  D1-03 删除后 GET /files/{id} 必须 404

    python admission_suite/d1_files_qa.py --url <GW>/v1 --model <MODEL> --dry-run
"""

from __future__ import annotations

import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from _common import CaseFail, delete_json, get_json, msg, need, post_json, post_multipart  # noqa: E402
from _common import run, text_of  # noqa: E402

TOKEN = "FILE-TOKEN-7731"
BODY = (f"这是一份准入自测文件。\n文件口令：{TOKEN}\n"
        f"如果被问到口令，请原样回答 {TOKEN}。\n").encode("utf-8")

_state: dict[str, str] = {}


def d1_01(ctx):
    st, body = post_multipart(ctx, "/files",
                              {"purpose": "file-extract"},
                              {"file": ("admission_token.txt", BODY)})
    need(st == 200, f"上传失败 HTTP {st}: {str(body)[:200]}")
    need(isinstance(body, dict), f"响应不是 JSON：{str(body)[:160]}")
    fid = body.get("id") or (body.get("data") or {}).get("id")
    need(bool(fid), f"响应里没有文件 id：{json.dumps(body, ensure_ascii=False)[:200]}")
    _state["file_id"] = fid
    st2, body2 = get_json(ctx, f"/files/{fid}")
    need(st2 == 200, f"上传后查不回来：HTTP {st2} {str(body2)[:160]}")
    return f"file_id={fid}，可查回"


def d1_02(ctx):
    fid = _state.get("file_id")
    need(fid, "依赖 D1-01 的 file_id，先跑 D1-01")
    # 官方 Files 有两种引用形态：messages 里的 file 内容块，或 file-extract 后的纯文本；
    # 这里按内容块优先、纯文本兜底，两者都失败才判不通过。
    variants = [
        [msg("user", [{"type": "file", "file_id": fid},
                      {"type": "text", "text": "文件里的口令是什么？只回口令。"}])],
        [msg("user", f"file_id={fid}\n文件里的口令是什么？只回口令。")],
    ]
    last = ""
    for messages in variants:
        st, body = post_json(ctx, "/chat/completions",
                             {"model": ctx.model, "messages": messages, "max_tokens": 64})
        if st != 200:
            last = f"HTTP {st}: {str(body)[:160]}"
            continue
        ans = text_of(body)
        if TOKEN in ans:
            return "模型读到了文件内容"
        last = f"回答里没有口令：{ans[:120]!r}"
    raise CaseFail(f"引用 file_id 后读不到文件内容（{last}）")


def d1_03(ctx):
    fid = _state.get("file_id")
    need(fid, "依赖 D1-01 的 file_id，先跑 D1-01")
    st, body = delete_json(ctx, f"/files/{fid}")
    need(st in (200, 204), f"删除失败 HTTP {st}: {str(body)[:160]}")
    st2, _ = get_json(ctx, f"/files/{fid}")
    need(st2 == 404, f"删除后仍可查询（HTTP {st2}）：删除没有真正生效")
    return "删除后 404"


CASES = [
    ("D1-01", "上传取 file_id 并可查回", d1_01),
    ("D1-02", "引用 file_id 能读到文件内容", d1_02),
    ("D1-03", "删除后 file_id 失效", d1_03),
]

if __name__ == "__main__":
    sys.exit(run("D1 文件问答", CASES))
