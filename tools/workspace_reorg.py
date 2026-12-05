#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""工作区整理器（可逆）。

设计原则：
  1. 只做"移动"，不做"删除"：所有被清出的东西进入 _attic/，保留原相对路径。
  2. 白名单优先：任何一组整理都先算出 keep 集，其余才动。
  3. 每次运行写 _attic/MANIFEST.tsv，逐条记录 原路径 -> 新路径 + 字节数。
  4. --dry-run 只打印计划，不落盘。

用法：
  python tools/workspace_reorg.py --dry-run
  python tools/workspace_reorg.py --apply
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import sys
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
ATTIC = ROOT / "_attic"

# ---------------------------------------------------------------- 保留清单

# 27 个参数化入口（4 个必须在根目录：它们的 ROOT_DIR = 文件父目录，
# 依赖 compatibility_suite/ 与 inputs/ 的相对位置）
KEEP_ROOT_PY = {
    "pin_channel_suite.py",
    "matrix_tier_runner.py",
    "probe_374_three_protocols_usage.py",
    "probe_327_three_protocols.py",  # replay_evidence_jsonl.py 直接 import
}

KEEP_SCRIPTS_PY = {
    "fetch_newapi_logs.py",
    "site_creds.py",
    "replay_evidence_jsonl.py",
    "probe_count_token_failed.py",
    "probe_testenv_url_parse.py",
    "pindu_cache_write_test.py",
    "cache_ttl_tier_verify.py",
    "channel_cache_write_matrix_test.py",
    "_multi_ch_cache_write.py",
    "kimi_k31_stream_cache_usage_test.py",
    "kimi_k31_cache_options_stream_test.py",
    "bench_kimi_extreme_input.py",
    "seedance_video_client.py",
    "_probe_node_affinity.py",
    "_probe_stream_router.py",
    "json_cn_value_final.py",
    "json_cn_value_probe.py",
    "json_cn_value_diag.py",
    "json_cn_evidence.py",
    "json_cn_hypothesis_probe.py",
    "json_cn_rawbytes_probe.py",
    "json_cn_reasoning_evidence.py",
    "json_cn_rootcause_probe.py",
}

# 用户口径：国内站 + 国外站 + video 站三张计价清单
KEEP_XLSX = {
    "国内平台_17模型_分项排序定价表_留空折扣.xlsx",
    "国内平台_17模型_分项排序定价表_优化版.xlsx",
    "国外站与video站_模型计价清单.xlsx",
    "国外站与video站_模型计价清单_只读采集.xlsx",
}

# 根目录必须留下的非脚本文件
KEEP_ROOT_FILES = {
    "AGENTS.md", "CLAUDE.md", "README.md", "AGENTS.local.md",
    ".gitignore", ".env", "测试参数和key.env",
    "Jenkinsfile",
    "pin_targets.json", "pin_targets.example.json",
    "run_jenkins_job.sh", "run_cache_write_job.sh", "run_pin_channel_job.sh",
}

# 这些目录不参与整理（第三方源码 / 运行时 / 已归档）
PROTECTED_DIRS = {
    ".git", "__pycache__", "_attic", "node_modules",
    "tools", ".agents", "reports", "inputs", "docs",
    "compatibility_suite", "replay_bench",
    "kimi-K3基准测试指导", "kimi-k3准入测试",
    "scratch", ".secrets", ".dsh-acl-recovery", ".npm-cache",
}

# 整体搬进 _attic 的目录（成组，保持内部结构）
ATTIC_DIR_GROUPS = {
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
    "third-party": [
        "harvey-labs-main",
        "new-api-main",
        "_forgejo_kit",
    ],
    "web-scaffold": [
        "apps",
        "packages",
        "services",
        "workers",
        "packaging",
        "ab_test_docker",
        "docker-desktop",
    ],
    "agent-scratch": [
        ".tmp_home",
        ".tmp_js",
        ".tmp_upload",
        ".workbuddy",
        ".reasonix",
        "exported_skills",
        "diagram",
        "lab",
        "config_test_dir",
    ],
    "tools-export": [
        "_tools",
    ],
}

# 根目录散落文件 -> _attic/root-junk（.csv 是日志导出，保留在根）
ROOT_JUNK_EXT = {
    ".zip", ".mp4", ".mov", ".log", ".bak", ".png", ".docx",
    ".ndjson", ".xmind", ".pdf", ".txt", ".db",
}
# 随 Web 脚手架一起归档
SCAFFOLD_ROOT_FILES = {
    "package.json", "package-lock.json", "tsconfig.base.json",
    "Dockerfile",  # CMD python3 web_server.py，该文件已不存在（死引用）
}
ROOT_JUNK_JSON_EXEMPT = {"pin_targets.json", "pin_targets.example.json"} | SCAFFOLD_ROOT_FILES


# ---------------------------------------------------------------- 搬运工具

class Row:
    __slots__ = ("src", "dst", "kind", "size")

    def __init__(self, src: Path, dst: Path, kind: str):
        self.src = src
        self.dst = dst
        self.kind = kind
        try:
            self.size = src.stat().st_size if src.is_file() else -1
        except OSError:
            self.size = -1


def _plan_move(src: Path, group: str, rows: list[Row], dry: bool) -> None:
    rel = src.relative_to(ROOT)
    dst = ATTIC / group / rel
    rows.append(Row(src, dst, group))


def _do_move(rows: list[Row], dry: bool) -> tuple[int, int]:
    ok = fail = 0
    for r in rows:
        if dry:
            ok += 1
            continue
        try:
            r.dst.parent.mkdir(parents=True, exist_ok=True)
            if r.dst.exists():
                # 同名冲突：加时间后缀，绝不覆盖
                stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
                r.dst = r.dst.with_name(f"{r.dst.stem}.{stamp}{r.dst.suffix}")
            shutil.move(str(r.src), str(r.dst))
            moved_ok.add(r.src)
            ok += 1
        except Exception as exc:  # noqa: BLE001
            fail += 1
            rows_failed.append((str(r.src), repr(exc)))
    return ok, fail


rows_failed: list[tuple[str, str]] = []
moved_ok: set[Path] = set()


# ---------------------------------------------------------------- 各组计划

def plan_py(rows: list[Row]) -> None:
    for p in sorted(ROOT.glob("*.py")):
        if p.name not in KEEP_ROOT_PY:
            _plan_move(p, "scripts", rows, True)
    for p in sorted((ROOT / "scripts").glob("*.py")):
        if p.name not in KEEP_SCRIPTS_PY:
            _plan_move(p, "scripts", rows, True)


def plan_html(rows: list[Row]) -> None:
    for p in sorted(ROOT.rglob("*.html")):
        rel = p.relative_to(ROOT)
        top = rel.parts[0]
        if top in {".git", "_attic", "node_modules"}:
            continue
        if any(part == "_attic" for part in rel.parts):
            continue
        _plan_move(p, "html", rows, True)


def plan_xlsx(rows: list[Row]) -> None:
    for p in sorted(ROOT.glob("*.xlsx")):
        if p.name.startswith("~$") or p.name not in KEEP_XLSX:
            _plan_move(p, "xlsx", rows, True)
    for p in sorted((ROOT / "reports").rglob("*.xlsx")):
        _plan_move(p, "xlsx", rows, True)


def plan_root_junk(rows: list[Row]) -> None:
    for p in sorted(ROOT.iterdir()):
        if not p.is_file():
            continue
        name = p.name
        if name in KEEP_ROOT_FILES or name in KEEP_ROOT_PY or name in KEEP_XLSX:
            continue
        if name.endswith(".py"):
            continue  # 由 plan_py 处理
        if name in SCAFFOLD_ROOT_FILES or name == ".dockerignore":
            _plan_move(p, "web-scaffold", rows, True)
            continue
        ext = p.suffix.lower()
        hit = False
        if ext in ROOT_JUNK_EXT:
            hit = True
        elif ext == ".json" and name not in ROOT_JUNK_JSON_EXEMPT:
            hit = True
        elif name.startswith(".tmp_"):
            hit = True
        if hit:
            _plan_move(p, "root-junk", rows, True)


def plan_dirs(rows: list[Row]) -> None:
    for group, names in ATTIC_DIR_GROUPS.items():
        for name in names:
            p = ROOT / name
            if p.exists():
                _plan_move(p, group, rows, True)


def plan_reports(rows: list[Row]) -> None:
    """reports/ 顶层按月份归档；非证据类文档留在顶层。"""
    rep = ROOT / "reports"
    if not rep.exists():
        return
    keep_top = {".md", ".xmind", ".pdf"}
    for p in sorted(rep.iterdir()):
        if p.is_dir():
            continue
        if p.suffix.lower() in keep_top:
            continue
        stamp = datetime.fromtimestamp(p.stat().st_mtime).strftime("%Y-%m")
        dst = rep / stamp / p.name
        if dst.exists():
            continue
        rows.append(Row(p, dst, f"reports/{stamp}"))


# ---------------------------------------------------------------- 入口

def main() -> int:
    ap = argparse.ArgumentParser(description="工作区整理（移动式，可逆）")
    ap.add_argument("--apply", action="store_true", help="真正执行（默认 dry-run）")
    ap.add_argument("--only", default="", help="只跑某一组：py/html/xlsx/rootjunk/dirs/reports")
    args = ap.parse_args()
    dry = not args.apply

    rows: list[Row] = []
    groups = {
        "py": plan_py, "html": plan_html, "xlsx": plan_xlsx,
        "rootjunk": plan_root_junk, "dirs": plan_dirs, "reports": plan_reports,
    }
    for name, fn in groups.items():
        if args.only and name != args.only:
            continue
        fn(rows)

    # 去重（同一文件可能被多条规则命中）
    seen, uniq = set(), []
    for r in rows:
        key = str(r.src)
        if key in seen:
            continue
        seen.add(key)
        uniq.append(r)
    rows = uniq

    ok, fail = _do_move(rows, dry)

    # 分组统计
    stat: dict[str, list[Row]] = {}
    for r in rows:
        stat.setdefault(r.kind, []).append(r)

    print("=" * 78)
    print("工作区整理计划" + ("（DRY-RUN，未落盘）" if dry else "（已执行）"))
    print("=" * 78)
    total_bytes = 0
    for kind in sorted(stat):
        items = stat[kind]
        size = sum(r.size for r in items if r.size > 0)
        total_bytes += size
        print(f"{kind:<28} {len(items):>5} 项   {size / 1048576:>8.1f} MB")
        for r in items[:3]:
            print(f"    · {r.src.relative_to(ROOT)}")
        if len(items) > 3:
            print(f"    · …… 其余 {len(items) - 3} 项")
    print("-" * 78)
    print(f"合计 {len(rows)} 项，{total_bytes / 1048576:.1f} MB；成功 {ok}，失败 {fail}")
    if rows_failed:
        for src, err in rows_failed[:10]:
            print(f"  !! {src}: {err}")

    if not dry:
        ATTIC.mkdir(exist_ok=True)
        man = ATTIC / "MANIFEST.tsv"
        new = not man.exists()
        with man.open("a", encoding="utf-8", newline="") as fh:
            if new:
                fh.write("time\tkind\tsrc\tdst\tbytes\n")
            ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            for r in rows:
                if r.src in moved_ok:
                    try:
                        dst_txt = str(r.dst.relative_to(ROOT))
                    except ValueError:
                        dst_txt = str(r.dst)
                    fh.write(f"{ts}\t{r.kind}\t{r.src.relative_to(ROOT)}\t"
                             f"{dst_txt}\t{r.size}\n")
        print(f"清单已追加：{man}")
    return 0 if fail == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
