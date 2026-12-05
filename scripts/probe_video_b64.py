# -*- coding: utf-8 -*-
"""video 站 seedance base64 输入验证（单条，最小化）。

测什么：`POST /v1/videos` 的 `image` 字段直接给 `data:image/png;base64,...`，
        video 站是否受理并真的出片（而不是只吃公网 URL / asset:// 私有资产）。

不测什么：私有资产上传、公网 URL 对照、其他模型、其他渠道、多轮复跑。

输出：reports/_video_b64_57.json（原始报文体，Key 不落盘）
用法：python _tasks/_probe_video_b64.py [--model doubao-seedance-2-0-260128]
"""
from __future__ import annotations

import argparse
import base64
import json
import os
import sys
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "scripts"))

from seedance_video_client import (  # noqa: E402
    _json,
    _request,
    _solid_png,
    download_content,
    load_credentials,
    wait_video,
)

OUT_JSON = os.path.join(ROOT, "reports", "_video_b64_57.json")
OUT_MP4 = os.path.join(ROOT, "reports", "_video_b64_57.mp4")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--model", default="doubao-seedance-2-0-260128")
    ap.add_argument("--prompt", default="a red square slowly rotating on white background")
    ap.add_argument("--seconds", default="4")
    ap.add_argument("--resolution", default="480p")
    ap.add_argument("--poll-timeout", type=float, default=600)
    args = ap.parse_args()

    base, key, _pat = load_credentials()

    png = _solid_png(384, (200, 80, 60))
    b64 = base64.b64encode(png).decode("ascii")
    data_uri = "data:image/png;base64," + b64
    print(f"[probe] png={len(png)}B  base64={len(b64)}B  total={len(data_uri)}B")

    payload = {
        "model": args.model,
        "prompt": args.prompt,
        "seconds": str(args.seconds),
        "resolution": args.resolution,
        "image": data_uri,
    }
    record: dict[str, object] = {
        "model": args.model,
        "image_form": "data_uri_png_base64",
        "image_len": len(data_uri),
        "payload_keys": sorted(payload),
        "submit_request_body": {k: (v if k != "image" else v[:60] + f"...<{len(v)}B>")
                                for k, v in payload.items()},
    }

    t0 = time.time()
    st, body = _request(base + "/v1/videos", token=key, method="POST",
                        json_body=payload, timeout=120)
    text = body.decode("utf-8", "replace")
    print(f"[probe] POST /v1/videos -> {st}  ({time.time() - t0:.1f}s)")
    print(text[:2000])
    record["submit_status"] = st
    record["submit_body"] = text[:4000]

    data = _json(st, body)
    task_id = data.get("id") if isinstance(data, dict) else None
    record["task_id"] = task_id

    if st == 200 and task_id:
        print(f"[probe] 任务 {task_id}，轮询中 ...")
        try:
            final = wait_video(base, key, str(task_id), timeout=args.poll_timeout)
        except SystemExit as exc:
            record["poll_error"] = str(exc)
            print(f"[probe] 轮询失败：{exc}")
            final = {}
        if final:
            record["final"] = final
            print("[probe] final: " + json.dumps({
                "status": final.get("status"),
                "ratio": final.get("ratio"),
                "resolution": final.get("resolution"),
                "duration": final.get("duration"),
                "usage": final.get("usage"),
                "error": final.get("error"),
            }, ensure_ascii=False)[:800])
            if final.get("status") == "completed":
                try:
                    size = download_content(base, key, str(task_id), OUT_MP4)
                    record["content_bytes"] = size
                    print(f"[probe] 已保存 {OUT_MP4}（{size} 字节）")
                except SystemExit as exc:
                    record["content_error"] = str(exc)
                    print(f"[probe] 下载失败：{exc}")

    # 判定与退出码语义（先算再落盘，保证 JSON 自带 verdict）：
    #   网关给出结构化结论（4xx 拒绝 / 任务 completed|failed）算「测得结论」→ exit 0；
    #   传输层故障 / 5xx / 超时 → 本次测量不可信 → exit 1。
    if st == 200 and task_id:
        status = (record.get("final") or {}).get("status")
        if status in ("completed", "failed"):
            verdict = "accepted_by_gateway"
        else:
            verdict = "no_terminal_state"
    elif 400 <= st < 500:
        verdict = "rejected_by_gateway"
    else:
        verdict = "transport_or_server_error"
    record["verdict"] = verdict

    record["elapsed_s"] = round(time.time() - t0, 1)
    os.makedirs(os.path.dirname(OUT_JSON), exist_ok=True)
    with open(OUT_JSON, "w", encoding="utf-8") as fh:
        json.dump(record, fh, ensure_ascii=False, indent=2)
    print(f"[probe] 结果写入 {OUT_JSON}（verdict={verdict}）")
    return 0 if verdict in ("accepted_by_gateway", "rejected_by_gateway") else 1


if __name__ == "__main__":
    sys.exit(main())
