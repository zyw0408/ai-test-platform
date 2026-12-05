#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""把上次整理因权限中断而残留的目录/文件，增量合并进 _attic/ 对应位置。

与 workspace_reorg.py 的区别：目标已存在时不改名，而是逐文件合并，
避免产生 `dir.20261116-143000` 这类并列目录。
"""
from __future__ import annotations

import shutil
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
ATTIC = ROOT / "_attic"

# 与 workspace_reorg.ATTIC_DIR_GROUPS 保持一致
GROUPS = {
    "media-and-output": [
        "test_output_channel_332_cache_ladder",
        "test_output_channel_332_three_protocols",
        "test_output_glm53_cache_key3",
        "test_output_glm53_cache_ttl_and_stability",
        "test_output_glm53_flash_cache",
        "test_output_glm53_flash_cache_nonstream",
        "test_output_glm53_flash_video_50m",
        "test_output_glm53_flash_video_50m_key4",
        "test_output_kimi_k3_cache_ladder",
        "test_output_kimi_k3_cache_ttl",
        "test_output_kimi_k3_cache_variants",
        "test_output_kimi_k3_messages_middle_injection",
        "test_output_kimi_k3_transit_injection",
        "_pdf_pages",
        "_retest_run",
        "package_ttl_verify",
        "site_341_data",
        "中博统计定时任务",
    ],
    "third-party": ["harvey-labs-main", "new-api-main", "_forgejo_kit"],
    "web-scaffold": [
        "apps", "packages", "services", "workers", "packaging",
        "ab_test_docker", "docker-desktop",
    ],
    "agent-scratch": [
        ".tmp_home", ".tmp_js", ".tmp_upload", ".workbuddy",
        ".reasonix", "exported_skills", "diagram", "lab", "config_test_dir",
        "scratch", "temp", ".tmp_pyc", "__pycache__",
    ],
    "tools-export": ["_tools"],
}

ok = fail = 0
fails: list[tuple[str, str]] = []


def merge_file(src: Path, dst: Path) -> None:
    global ok, fail
    try:
        dst.parent.mkdir(parents=True, exist_ok=True)
        if dst.exists():
            src.unlink()           # 目标已有：删源（内容以 attic 为准）
        else:
            shutil.move(str(src), str(dst))
        ok += 1
    except Exception as exc:  # noqa: BLE001
        fail += 1
        fails.append((str(src), repr(exc)))


def merge_tree(src: Path, dst: Path) -> None:
    for p in sorted(src.rglob("*")):
        if p.is_dir():
            continue
        rel = p.relative_to(src)
        merge_file(p, dst / rel)


def main() -> int:
    dry = "--apply" not in sys.argv
    for group, names in GROUPS.items():
        for name in names:
            src = ROOT / name
            if not src.exists():
                continue
            dst = ATTIC / group / name
            n = len([1 for _ in src.rglob('*') if _.is_file()]) if src.is_dir() else 1
            print(f"{'PLAN' if dry else 'MERGE'} {group}/{name}  ({n} 个文件)")
            if dry:
                continue
            if src.is_dir():
                merge_tree(src, dst)
                # 清掉空壳（只删确认已空的目录）
                for d in sorted((x for x in src.rglob("*") if x.is_dir()),
                                key=lambda x: len(x.parts), reverse=True):
                    try:
                        d.rmdir()
                    except OSError:
                        pass
                try:
                    src.rmdir()
                except OSError as exc:
                    print(f"   !! 目录未清空，保留：{src} ({exc})")
            else:
                merge_file(src, dst)
    print("-" * 70)
    print(f"{'待处理' if dry else '已合并'}：成功 {ok}，失败 {fail}")
    for f in fails[:15]:
        print(f"  !! {f[0]}: {f[1]}")
    return 0 if fail == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
