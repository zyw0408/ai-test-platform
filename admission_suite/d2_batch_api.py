#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""D2 Batch API · 准入补测（原仓库唯一那项是证据回放，等于没有）

官方口径：上传 jsonl（purpose=batch）→ 建 batch → 轮询 → 下载结果；
custom_id 必须与输入一一对应，批量价比在线便宜约 40%。

准入断言：
  D2-01 提交 3 行 jsonl 能拿到 batch id 且状态可查
  D2-02 轮询到终态（completed / failed，超时要报不通过而不是挂住）
  D2-03 结果行 custom_id 与输入一一对应，缺行或多行都不通过

    python admission_suite/d2_batch_api.py --url <GW>/v1 --model <MODEL> --dry-run
"""

from __future__ import annotations

import json
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from _common import CaseFail, get_json, msg, need, post_json, post_multipart  # noqa: E402
from _common import run  # noqa: E402

IDS = ["b1", "b2", "b3"]
_state: dict[str, str] = {}
POLL_LIMIT_S = 300


def _jsonl(model: str) -> bytes:
    lines = []
    for i, cid in enumerate(IDS):
        lines.append(json.dumps({
            "custom_id": cid,
            "method": "POST",
            "url": "/v1/chat/completions",
            "body": {"model": model, "max_tokens": 32,
                     "messages": [msg("user", f"只回数字 {i + 1}")]},
        }, ensure_ascii=False))
    return ("\n".join(lines) + "\n").encode("utf-8")


def d2_01(ctx):
    st, body = post_multipart(ctx, "/files", {"purpose": "batch"},
                              {"file": ("admission_batch.jsonl", _jsonl(ctx.model))})
    need(st == 200, f"上传 jsonl 失败 HTTP {st}: {str(body)[:200]}")
    fid = (body or {}).get("id") if isinstance(body, dict) else None
    need(bool(fid), f"没拿到 input_file_id：{str(body)[:200]}")
    st2, b2 = post_json(ctx, "/batches", {
        "input_file_id": fid,
        "endpoint": "/v1/chat/completions",
        "completion_window": "24h",
    })
    need(st2 == 200, f"建 batch 失败 HTTP {st2}: {str(b2)[:220]}")
    bid = (b2 or {}).get("id") if isinstance(b2, dict) else None
    need(bool(bid), f"没拿到 batch id：{str(b2)[:200]}")
    _state["batch_id"] = bid
    return f"batch={bid} 状态={(b2 or {}).get('status')}"


def d2_02(ctx):
    bid = _state.get("batch_id")
    need(bid, "依赖 D2-01 的 batch id，先跑 D2-01")
    t0 = time.time()
    status = ""
    while time.time() - t0 < POLL_LIMIT_S:
        st, body = get_json(ctx, f"/batches/{bid}")
        need(st == 200, f"查 batch 失败 HTTP {st}: {str(body)[:160]}")
        status = str((body or {}).get("status") or "").lower()
        if status in ("completed", "failed", "cancelled", "expired"):
            break
        time.sleep(5)
    need(status in ("completed", "failed", "cancelled", "expired"),
         f"{POLL_LIMIT_S}s 内没到终态，最后状态={status or '空'}")
    need(status == "completed", f"批任务终态是 {status}（不是 completed）")
    ofid = (body or {}).get("output_file_id")
    need(bool(ofid), "completed 但没有 output_file_id：拿不到结果")
    _state["output_file_id"] = ofid
    return f"completed in {int(time.time() - t0)}s"


def d2_03(ctx):
    fid = _state.get("output_file_id")
    need(fid, "依赖 D2-02 的 output_file_id，先跑 D2-01/D2-02")
    st, body = get_json(ctx, f"/files/{fid}/content")
    need(st == 200, f"下载结果失败 HTTP {st}: {str(body)[:160]}")
    text = body if isinstance(body, str) else json.dumps(body, ensure_ascii=False)
    got = []
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            got.append(json.loads(line).get("custom_id"))
        except Exception:
            continue
    need(sorted(x for x in got if x) == sorted(IDS),
         f"custom_id 没对齐：期望 {IDS}，实得 {got}")
    return f"{len(got)} 行全部对齐"


CASES = [
    ("D2-01", "提交 jsonl 并建 batch", d2_01),
    ("D2-02", "轮询到 completed", d2_02),
    ("D2-03", "结果 custom_id 一一对应", d2_03),
]

if __name__ == "__main__":
    sys.exit(run("D2 Batch API", CASES))
