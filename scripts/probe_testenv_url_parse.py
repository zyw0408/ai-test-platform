#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""
在测试环境 test.pinducloud.com.cn 上复跑 count_token_failed / URL 解析类用例。

设计要点：
  - 复用脚本 probe_count_token_failed.py 的 build_cases() / run_case() / render_html()，
    保证 payload 与生产渠道 391 逐字节一致；
  - 只把 BASE_URL 与 Key 换成测试环境（Key 走环境变量，不硬编码）；
  - 输出独立前缀的 JSON + HTML，不覆盖 391 的结论文件。

用法：
  set TKEY=sk-xxxx
  python scripts/probe_testenv_url_parse.py --model kimi-k3
"""
import argparse
import io
import json
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import probe_count_token_failed as base  # noqa: E402

DEFAULT_BASE = "https://test.pinducloud.com.cn"
DEFAULT_MODEL = "kimi-k3"
DEFAULT_PREFIX = "testenv_kimi_k3_url_parse"


def resolve_key(cli_key: str) -> str:
    """优先级：--key > 环境变量 TKEY / TEST_ENV_KEY。"""
    k = (cli_key or "").strip()
    if k:
        return k
    for name in ("TKEY", "TEST_ENV_KEY"):
        v = (os.getenv(name) or "").strip()
        if v:
            return v
    raise SystemExit("[!] 未提供 Key：请设置环境变量 TKEY 或传 --key")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--key", default=None, help="测试环境 Key（不传则读环境变量 TKEY）")
    ap.add_argument("--base-url", default=DEFAULT_BASE)
    ap.add_argument("--model", default=DEFAULT_MODEL)
    ap.add_argument("--out-dir", default=base.REPORTS_DIR)
    ap.add_argument("--prefix", default=DEFAULT_PREFIX)
    ap.add_argument("--case", default=None, help="只跑指定用例")
    args = ap.parse_args()

    key = resolve_key(args.key)
    masked = base.mask_key(key)
    ctx = base.make_ssl_ctx()

    # 关键：run_case 内部读的是模块级 BASE_URL，这里覆盖掉
    base.BASE_URL = args.base_url.rstrip("/")

    cases = base.build_cases()
    for c in cases:
        c["payload"]["model"] = args.model
    if args.case:
        cases = [c for c in cases if c["name"] == args.case]
        if not cases:
            print(f"[!] 未找到用例 {args.case}")
            return 2

    print(f"[i] 目标 {base.BASE_URL}{base.ENDPOINT} | 模型 {args.model}")
    print(f"[i] Key {masked} | 用例 {len(cases)} 个 | 串行 | 超时 {base.TIMEOUT_SEC}s\n")

    results = []
    for c in cases:
        print(f"[>] {c['name']} ...", end=" ", flush=True)
        r = base.run_case(c, key, ctx)
        results.append(r)
        print(f"HTTP {r['http_status']} | {r['elapsed_sec']}s | "
              f"error.code={r['error_code']} | 命中={r['keywords_hit']} | "
              f"{'复现' if r['reproduced'] else '未复现'}")
        if r["error_type"]:
            print(f"    [!] {r['error_type']}: {r['error_message']}")

    meta = {
        "generated_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        "environment": "test",
        "channel": None,
        "model": args.model,
        "base_url": base.BASE_URL,
        "endpoint": base.ENDPOINT,
        "timeout_sec": base.TIMEOUT_SEC,
        "key_masked": masked,
        "cases_total": len(results),
    }

    os.makedirs(args.out_dir, exist_ok=True)
    json_path = os.path.join(args.out_dir, args.prefix + ".json")
    html_path = os.path.join(args.out_dir, args.prefix + ".html")

    with io.open(json_path, "w", encoding="utf-8") as f:
        json.dump({"meta": meta, "results": results}, f, ensure_ascii=False, indent=2)
    with io.open(html_path, "w", encoding="utf-8") as f:
        f.write(base.render_html(results, meta))

    print(f"\n[OK] JSON -> {json_path}")
    print(f"[OK] HTML -> {html_path}")

    core = next((r for r in results if r["name"] == "invalid_ctrl_char_stream"), None)
    if core:
        print(f"\n[i] 核心结论：invalid_ctrl_char_stream -> HTTP {core['http_status']} | "
              f"count_token_failed {'已复现' if core['reproduced'] else '未复现'}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
