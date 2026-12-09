"""把 481 项测试项台账去重成「一份干净集合」，并挂上可执行器，产出 ci/item_matrix.json。

输入：temp/_items_classified.json（由 temp/_classify_items.py 生成，481 项带 merge_key）
输出：ci/item_matrix.json（去重后的规范集 + 丢弃映射 + 统计）、reports/2026-12/测试项台账_去重版.xlsx

去重口径（一条 merge_key 只留一份）：
  1. 先看能不能单跑：能按用例号单独执行的脚本（case 类）优先于整脚本跑（script 类），
     script 类优先于只剩历史证据的矩阵 JSON（evidence 类）；
  2. 同为 case 类时，留名字更长（信息更全）的那条，仍并列按脚本路径字典序取稳。
  没被选中的项不删除，写进 dropped[]，保留「谁被谁吸收」的追溯链。

用法：
    python ci/build_item_matrix.py            # 重建 ci/item_matrix.json（+ xlsx）
    python ci/build_item_matrix.py --no-xlsx  # 只出 JSON
"""
from __future__ import annotations

import argparse
import json
import sys
from collections import Counter, defaultdict
from datetime import datetime
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
SRC = ROOT / "temp" / "_items_classified.json"
OUT_JSON = HERE / "item_matrix.json"
OUT_XLSX = ROOT / "reports" / "2026-12" / "测试项台账_去重版.xlsx"

# ---------------------------------------------------------------- 可执行器表
# template 里的 {id} / {no} 由 runner 填；env 列说明该脚本认哪个环境变量取 Key
EXECUTORS: dict[str, dict] = {
    "compatibility_suite/api_compat_probe.py": {
        "kind": "case", "script": "compatibility_suite/api_compat_probe.py",
        "argv": ["--case", "{id}"], "env": "API_COMPAT_KEY", "rank": 1,
    },
    "scripts/admission_cases_vendor119.json": {
        "kind": "case", "script": "scripts/admission_vendor119_runner.py",
        "argv": ["--only", "{id}"], "env": "NEWAPI_ADMIN_KEY", "rank": 2,
    },
    "scripts/probe_455_thinking_absent.py": {
        "kind": "case", "script": "scripts/probe_455_thinking_absent.py",
        "argv": ["--cond", "{id}"], "env": "NEWAPI_ADMIN_KEY", "rank": 3,
    },
    "scripts/yujian_cache_test.py": {
        "kind": "case", "script": "scripts/yujian_cache_test.py",
        "argv": ["--case", "{id}"], "env": "YUJIAN_API_KEY", "rank": 4,
    },
    "scripts/kimi_k31_pro_chat_cache_acceptance.py": {
        "kind": "case", "script": "scripts/kimi_k31_pro_chat_cache_acceptance.py",
        "argv": ["--cases", "{id}"], "env": "NEWAPI_ADMIN_KEY", "rank": 5,
    },
    "scripts/probe_kimi_k31_pro_feedback.py": {
        "kind": "case", "script": "scripts/probe_kimi_k31_pro_feedback.py",
        "argv": ["--items", "{no}"], "env": "SUPPLIER_API_KEY", "rank": 6,
    },
    # ---- 整脚本跑：脚本内部是矩阵或没有用例级开关，一项失败即整脚本失败 ----
    "scripts/admission_cases_vendor36.json": {
        "kind": "script", "script": "scripts/admission_vendor36_runner.py",
        "argv": [], "env": "NEWAPI_ADMIN_KEY", "rank": 20,
    },
    "scripts/缓存写入功能测试脚本.py": {
        "kind": "script", "script": "scripts/缓存写入功能测试脚本.py",
        "argv": [], "env": "NEWAPI_ADMIN_KEY", "rank": 21,
    },
    "scripts/pindu_cache_write_test.py": {
        "kind": "script", "script": "scripts/pindu_cache_write_test.py",
        "argv": ["--only", "mode"], "env": "NEWAPI_ADMIN_KEY", "rank": 22,
    },
    "scripts/cache_ttl_tier_verify.py": {
        "kind": "script", "script": "scripts/cache_ttl_tier_verify.py",
        "argv": [], "env": "NEWAPI_ADMIN_KEY", "rank": 23,
    },
    "kimi_k3_suite/kimi-k3/test_functional.py": {
        "kind": "script", "script": "kimi_k3_suite/kimi-k3/test_functional.py",
        "argv": ["--yes"], "env": "K3_KEY", "rank": 24,
    },
    "kimi_k3_suite/kimi-k3/test_kimi_k3_models.py": {
        "kind": "script", "script": "kimi_k3_suite/kimi-k3/test_kimi_k3_models.py",
        "argv": [], "env": "K3_KEY", "rank": 25,
    },
    # ---- 只剩历史证据的矩阵：没有执行器，只作为覆盖说明留在台账里 ----
    "scripts/admission_cases_vendor_report36.json": {
        "kind": "evidence", "script": "", "argv": [], "env": "", "rank": 90,
        "why": "两份验收报告抽取的静态矩阵，无 runner，改由 vendor119-admission 流水线复跑",
    },
    "vendor_retest/cases_vendor_retest.json": {
        "kind": "evidence", "script": "", "argv": [], "env": "", "rank": 91,
        "why": "424 复测证据矩阵，复测脚本已归档，仅作历史证据",
    },
}

# probe_kimi_k31_pro_feedback 的 id 是 item<N>，runner 认数字
def item_no(item_id: str) -> str:
    digits = "".join(ch for ch in item_id if ch.isdigit())
    return digits or "1"


def executor_for(item: dict) -> dict:
    f = item["file"]
    if f in EXECUTORS:
        return EXECUTORS[f]
    # 其余单点探针/套件：整脚本跑，没有用例级开关
    return {"kind": "script", "script": f, "argv": [], "env": "NEWAPI_ADMIN_KEY",
            "rank": 40, "why": "单点探针，脚本即用例"}


_SEQ: dict[str, int] = {}


def _untitled_seq(file: str) -> int:
    _SEQ[file] = _SEQ.get(file, 0) + 1
    return _SEQ[file]


def pick(group: list[dict]) -> dict:
    """同 merge_key 内选代表：执行粒度优先 → 名字更长 → 路径字典序。"""
    def key(it):
        ex = executor_for(it)
        return (ex["rank"], -len(it.get("name") or ""), it["file"], it["id"])
    return sorted(group, key=key)[0]


def main() -> int:
    ap = argparse.ArgumentParser(description="测试项去重 → ci/item_matrix.json")
    ap.add_argument("--src", default=str(SRC), help="分类后的台账 JSON")
    ap.add_argument("--out", default=str(OUT_JSON))
    ap.add_argument("--no-xlsx", action="store_true", help="不写 xlsx")
    args = ap.parse_args()

    src = Path(args.src)
    if not src.exists():
        print(f"缺少输入 {src}：先跑 temp/_classify_items.py", file=sys.stderr)
        return 2
    items = json.loads(src.read_text(encoding="utf-8"))

    groups: dict[str, list[dict]] = defaultdict(list)
    for it in items:
        groups[it["merge_key"]].append(it)

    kept, dropped = [], []
    for mk, grp in groups.items():
        rep = pick(grp)
        ex = executor_for(rep)
        row = dict(rep)
        row["merge_size"] = len(grp)
        # 矩阵里有些节点没抽到 id（分类包装节点），按「文件名 + 序号」补一个稳定 ID
        if not row.get("id"):
            row["id"] = f"{Path(row['file']).stem}#{_untitled_seq(row['file'])}"
        row["exec_kind"] = ex["kind"]
        row["exec_script"] = ex["script"]
        row["exec_argv"] = [a.replace("{id}", rep["id"]).replace("{no}", item_no(rep["id"]))
                            for a in ex["argv"]]
        if ex.get("why"):
            row["exec_why"] = ex["why"]
        kept.append(row)
        for other in grp:
            if other is rep:
                continue
            dropped.append({**other, "absorbed_by": rep["id"], "absorbed_file": rep["file"]})

    kept.sort(key=lambda r: (r["branch"], r["dim"], r["id"]))
    dropped.sort(key=lambda r: (r["dim"], r["id"]))

    by_branch = Counter(r["branch"] for r in kept)
    by_dim = Counter(r["dim_name"] for r in kept)
    by_kind = Counter(r["exec_kind"] for r in kept)

    payload = {
        "meta": {
            "generated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "source": src.as_posix(),
            "total_raw": len(items),
            "total_clean": len(kept),
            "duplicates_removed": len(dropped),
            "merge_groups": sum(1 for g in groups.values() if len(g) > 1),
            "by_branch": dict(by_branch),
            "by_dim": dict(by_dim),
            "by_exec_kind": dict(by_kind),
        },
        "items": kept,
        "dropped": dropped,
    }
    out = Path(args.out)
    out.write_text(json.dumps(payload, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")

    print(f"清洗完成：{len(items)} 项 → {len(kept)} 项（合并 {len(dropped)} 项，"
          f"{payload['meta']['merge_groups']} 个重复组）")
    for k, v in by_branch.most_common():
        print(f"  {k:<8} {v}")
    print("执行粒度：" + "、".join(f"{k} {v}" for k, v in by_kind.most_common()))
    print(f"JSON {out}")

    if not args.no_xlsx:
        try:
            write_xlsx(payload)
        except ImportError:
            print("（跳过 xlsx：当前解释器没有 openpyxl，用 bundled python 重跑）")
    return 0


def write_xlsx(payload: dict) -> None:
    from openpyxl import Workbook
    from openpyxl.styles import Alignment, Font, PatternFill
    from openpyxl.utils import get_column_letter

    wb = Workbook()
    head_font = Font(bold=True, color="FFFFFF")
    head_fill = PatternFill("solid", fgColor="305496")

    def sheet(title, headers, rows, widths):
        ws = wb.create_sheet(title)
        ws.append(headers)
        for c in ws[1]:
            c.font, c.fill = head_font, head_fill
            c.alignment = Alignment(vertical="center")
        for r in rows:
            ws.append(r)
        for i, w in enumerate(widths, 1):
            ws.column_dimensions[get_column_letter(i)].width = w
        ws.freeze_panes = "A2"
        ws.auto_filter.ref = ws.dimensions
        return ws

    m = payload["meta"]
    wb.remove(wb.active)

    stats = [["原始测试项", m["total_raw"]], ["去重后", m["total_clean"]],
             ["合并掉", m["duplicates_removed"]], ["重复组数", m["merge_groups"]]]
    stats += [["", ""], ["— 按官方维度 —", ""]]
    stats += [[k, v] for k, v in sorted(m["by_dim"].items(), key=lambda kv: -kv[1])]
    stats += [["", ""], ["— 按执行粒度 —", ""]]
    stats += [[k, v] for k, v in sorted(m["by_exec_kind"].items(), key=lambda kv: -kv[1])]
    sheet("汇总", ["指标", "数值"], stats, [26, 14])

    rows = [[i, r["branch"], r["dim_name"], r["id"], r["name"], r["file"],
             r["exec_kind"], r["exec_script"] or "—", " ".join(r["exec_argv"]) or "—",
             r["merge_size"], r.get("exec_why", "")]
            for i, r in enumerate(payload["items"], 1)]
    sheet("去重后测试项", ["序号", "官方维度", "子能力", "测试项ID", "名称", "来源脚本",
                          "执行粒度", "执行脚本", "执行参数", "原组大小", "备注"],
          rows, [6, 12, 16, 26, 42, 36, 8, 36, 24, 9, 30])

    rows = [[r["dim_name"], r["id"], r["name"], r["file"], r["absorbed_by"], r["absorbed_file"]]
            for r in payload["dropped"]]
    sheet("被合并掉的项", ["子能力", "测试项ID", "名称", "原来源脚本", "被谁吸收", "吸收方脚本"],
          rows, [16, 26, 42, 36, 26, 36])

    OUT_XLSX.parent.mkdir(parents=True, exist_ok=True)
    wb.save(OUT_XLSX)
    print(f"XLSX {OUT_XLSX}")


if __name__ == "__main__":
    sys.exit(main())
