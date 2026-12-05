#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""把 scripts/json_cn_*.py 里硬编码的 `D:/AI接入测试平台/scripts` 改成脚本自身目录，
并补齐 `import os`。幂等：已改过的文件会被跳过。
"""
from __future__ import annotations

import re
import sys
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parent.parent / "scripts"
OLD = 'sys.path.insert(0, "D:/AI接入测试平台/scripts")'
NEW = 'sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))'

changed = skipped = 0
for path in sorted(SCRIPTS.glob("json_cn_*.py")):
    text = path.read_text(encoding="utf-8")
    if OLD not in text:
        print(f"SKIP {path.name}（无硬编码路径）")
        skipped += 1
        continue

    text = text.replace(OLD, NEW)

    # 在第一条顶层 import 行补 os（若无）
    if not re.search(r"^import .*\bos\b", text, re.M):
        def add_os(m: re.Match[str]) -> str:
            names = [n.strip() for n in m.group(1).split(",")]
            if "os" in names:
                return m.group(0)
            names.append("os")
            return "import " + ", ".join(sorted(names))

        text = re.sub(r"^import (.+)$", add_os, text, count=1, flags=re.M)

    path.write_text(text, encoding="utf-8")
    print(f"PATCH {path.name}")
    changed += 1

print("-" * 60)
print(f"已修改 {changed}，跳过 {skipped}")
sys.exit(0)
