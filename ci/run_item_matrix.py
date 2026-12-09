"""去重回归矩阵执行器：按 ci/item_matrix.json 跑干净集合，出与 119 项验收同款回执 + HTML。

设计要点
  · 用例粒度两档：case（脚本支持按用例号单跑）/ script（脚本内部是矩阵，整脚本跑，项继承结论）
  · evidence 档（只剩历史报告的静态矩阵）默认不跑，记为 SKIP 并写明原因
  · 回执 JSON 与 ci/render_vendor119_html.py 完全同构 —— 渲染出来的页面和 119 项验收一模一样
  · Key 只走环境变量，不进命令行；DRY_RUN 不发任何请求

用法
  python ci/run_item_matrix.py --self-test                 # 离线自检（查矩阵完整性，不发请求）
  python ci/run_item_matrix.py --dim A9,A1 --dry-run       # 只出计划与 HTML（灰色 GATED）
  python ci/run_item_matrix.py --dim A9 --url https://…/v1 --model kimi-k3 --channel 421
  python ci/run_item_matrix.py --kind case --limit 20 --out reports/2026-12/item_matrix_cn.json
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
MATRIX = HERE / "item_matrix.json"
RENDERER = HERE / "render_vendor119_html.py"
HEADING = "去重回归矩阵"

# 各执行脚本认哪些「业务值」开关（照抄各自 argparse，别凭印象加）
BASE_FLAGS: dict[str, list[str]] = {
    "compatibility_suite/api_compat_probe.py": ["--url", "{url}", "--model", "{model}", "--timeout", "{timeout}"],
    "scripts/admission_vendor119_runner.py": ["--base-url", "{url}", "--model", "{model}",
                                              "--channel", "{channel}", "--timeout", "{timeout}"],
    "scripts/admission_vendor36_runner.py": ["--channel", "{channel}", "--model", "{model}",
                                             "--timeout", "{timeout}"],
    "scripts/probe_455_thinking_absent.py": [],          # 网关写死在脚本里，只认 --cond
    "scripts/yujian_cache_test.py": ["--url", "{url}", "--model", "{model}",
                                     "--channel", "{channel}", "--timeout", "{timeout}"],
    "scripts/kimi_k31_pro_chat_cache_acceptance.py": ["--channel", "{channel}", "--model", "{model}"],
    "scripts/probe_kimi_k31_pro_feedback.py": ["--url", "{url}", "--model", "{model}",
                                               "--timeout", "{timeout}"],
    "scripts/缓存写入功能测试脚本.py": ["--url", "{url}", "--model", "{model}", "--channel", "{channel}"],
    "scripts/pindu_cache_write_test.py": ["--gateway", "{url}", "--model", "{model}", "--out", "{out}"],
    "scripts/cache_ttl_tier_verify.py": ["--out", "{out}"],
    "kimi_k3_suite/kimi-k3/test_functional.py": ["--model", "{model}", "--out-dir", "{outdir}"],
    "kimi_k3_suite/kimi-k3/test_kimi_k3_models.py": ["--models", "{model}", "--out-dir", "{outdir}"],
}

# 每个脚本认哪个环境变量取 Key（runner 只注入、不打印）
KEY_ENV: dict[str, str] = {
    "compatibility_suite/api_compat_probe.py": "API_COMPAT_KEY",
    "scripts/admission_vendor119_runner.py": "NEWAPI_ADMIN_KEY",
    "scripts/admission_vendor36_runner.py": "NEWAPI_ADMIN_KEY",
    "scripts/yujian_cache_test.py": "YUJIAN_API_KEY",
    "scripts/probe_kimi_k31_pro_feedback.py": "SUPPLIER_API_KEY",
    "scripts/缓存写入功能测试脚本.py": "NEWAPI_ADMIN_KEY",
    "scripts/pindu_cache_write_test.py": "NEWAPI_ADMIN_KEY",
    "scripts/cache_ttl_tier_verify.py": "NEWAPI_ADMIN_KEY",
    "kimi_k3_suite/kimi-k3/test_functional.py": "API_KEY",
    "kimi_k3_suite/kimi-k3/test_kimi_k3_models.py": "API_KEY",
}

# 只吃环境变量的脚本：把 BASE_URL / MODEL 也以环境变量给它们
ENV_PASS: dict[str, dict[str, str]] = {
    "kimi_k3_suite/kimi-k3/test_functional.py": {"BASE_URL": "{url}", "MODEL": "{model}"},
    "kimi_k3_suite/kimi-k3/test_kimi_k3_models.py": {"BASE_URL": "{url}"},
}

TAIL_LINES = 3


def load_matrix() -> dict:
    if not MATRIX.exists():
        raise SystemExit(f"缺少 {MATRIX}：先跑 python ci/build_item_matrix.py")
    return json.loads(MATRIX.read_text(encoding="utf-8"))


def select(items: list[dict], args) -> list[dict]:
    out = items
    if args.dim:
        want = {d.strip().upper() for d in args.dim.split(",") if d.strip()}
        out = [r for r in out if r["dim"].upper() in want]
    if args.branch:
        want = {b.strip() for b in args.branch.split(",") if b.strip()}
        out = [r for r in out if r["branch"] in want]
    if args.kind:
        want = {k.strip() for k in args.kind.split(",") if k.strip()}
        out = [r for r in out if r["exec_kind"] in want]
    if args.ids:
        want = {i.strip() for i in args.ids.split(",") if i.strip()}
        out = [r for r in out if r["id"] in want]
    if not args.include_evidence:
        out = [r for r in out if r["exec_kind"] != "evidence"]
    return out


def build_units(items: list[dict]) -> list[dict]:
    """case 项各成一个单元；script 项按执行脚本合并成一个单元。"""
    units, by_script = [], {}
    for r in items:
        if r["exec_kind"] == "case":
            units.append({"unit": r["id"], "kind": "case", "script": r["exec_script"],
                          "argv": list(r["exec_argv"]), "items": [r]})
        elif r["exec_kind"] == "evidence":
            units.append({"unit": r["id"], "kind": "evidence", "script": "", "argv": [], "items": [r],
                          "skip": r.get("exec_why") or "无执行器（历史证据）"})
        else:
            key = r["exec_script"]
            if key not in by_script:
                by_script[key] = {"unit": Path(key).stem, "kind": "script", "script": key,
                                  "argv": [], "items": []}
                units.append(by_script[key])
            by_script[key]["items"].append(r)
    return units


def fill(part: str, args) -> str:
    return str(part).format(url=args.url or "", model=args.model or "",
                            channel=args.channel or "", timeout=args.timeout,
                            out=args.out_dir, outdir=args.out_dir)


def solve(script: str, argv: list[str], args) -> list[str]:
    cmd = [args.python, script]
    cmd += [fill(a, args) for a in argv if fill(a, args)]
    cmd += [fill(a, args) for a in BASE_FLAGS.get(script, []) if fill(a, args)]
    if script == "compatibility_suite/api_compat_probe.py":
        cmd += ["--out", str(Path(args.out_dir) / "compat")]
    return cmd


def run_unit(u: dict, args) -> dict:
    """跑一个单元，返回 {verdict, rc, note, seconds, cmd}。"""
    if u.get("skip"):
        return {"verdict": "SKIP", "rc": 0, "note": u["skip"], "seconds": 0.0, "cmd": ""}
    if args.dry_run:
        return {"verdict": "GATED", "rc": 0, "note": "DRY_RUN：只列计划，未发请求",
                "seconds": 0.0, "cmd": " ".join(solve(u["script"], u["argv"], args))}

    cmd = solve(u["script"], u["argv"], args)
    env = dict(os.environ)
    env.setdefault("NO_COLOR", "1")
    if args.key:
        for name in {KEY_ENV.get(u["script"], "NEWAPI_ADMIN_KEY"), "NEWAPI_ADMIN_KEY",
                     "API_COMPAT_KEY", "K3_KEY"}:
            env[name] = args.key
    for name, tpl in ENV_PASS.get(u["script"], {}).items():
        if fill(tpl, args):
            env[name] = fill(tpl, args)

    t0 = time.time()
    try:
        p = subprocess.run(cmd, cwd=str(ROOT), env=env, capture_output=True,
                           text=True, encoding="utf-8", errors="replace",
                           timeout=args.unit_timeout)
        rc, out = p.returncode, (p.stdout or "") + (p.stderr or "")
        verdict = "PASS" if rc == 0 else "FAIL"
    except subprocess.TimeoutExpired as e:
        rc, verdict = 124, "ERROR"
        out = f"超时 {args.unit_timeout}s：" + str(e.output or "")
    except Exception as e:  # noqa: BLE001 —— 任何启动失败都算执行异常，别中断整轮
        rc, verdict = 125, "ERROR"
        out = f"启动失败：{e}"

    tail = [ln.strip() for ln in out.splitlines() if ln.strip()]
    note = " ｜ ".join(tail[-TAIL_LINES:])[:400]
    return {"verdict": verdict, "rc": rc, "note": note,
            "seconds": round(time.time() - t0, 1), "cmd": " ".join(cmd)}


def receipt_of(units: list[dict], results: list[dict], args) -> dict:
    cases = []
    for u, res in zip(units, results):
        for r in u["items"]:
            # GATED / SKIP 没有真实执行，别塞一条假断言（渲染出来会是「NG 期望 0 实得 0」）
            asserts = ([] if res["verdict"] in ("GATED", "SKIP")
                       else [{"op": "exit", "expect": "0", "actual": str(res["rc"]),
                              "ok": res["verdict"] == "PASS"}])
            cases.append({
                "id": r["id"],
                "tier": f"{r['dim']} {r['dim_name']}",
                "verdict": res["verdict"],
                "latency_s": res["seconds"] or None,
                "note": (res["note"] if len(u["items"]) == 1
                         else f"[{u['unit']}] {res['note']}"),
                "asserts": asserts,
            })
    counts = {}
    for c in cases:
        counts[c["verdict"]] = counts.get(c["verdict"], 0) + 1
    return {
        "meta": {
            "channel": args.channel or "—",
            "model": args.model or "—",
            "base_url": args.url or "—",
            "runner": "ci/run_item_matrix.py",
            "dry_run": bool(args.dry_run),
            "units": len(units),
            "generated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "matrix_clean": MATRIX.as_posix(),
        },
        "overall": "DRY_RUN" if args.dry_run else "ACCEPTANCE",
        "counts": counts,
        "cases": cases,
    }


def self_test() -> int:
    """离线自检：矩阵完整性 + 执行器存在性 + 模板占位是否都填得出来。"""
    m = load_matrix()
    errs = []
    ids = [r["id"] for r in m["items"]]
    dupes = {i for i in ids if ids.count(i) > 1}
    if dupes:
        errs.append(f"去重后仍有同 ID：{sorted(dupes)[:5]}")
    for r in m["items"]:
        if r["exec_kind"] == "evidence":
            continue
        sp = ROOT / r["exec_script"]
        if not sp.exists():
            errs.append(f"{r['id']}: 执行脚本不存在 {r['exec_script']}")
        if "{" in r["id"] or "}" in r["id"]:
            errs.append(f"{r['id']}: ID 含花括号")
        for a in r["exec_argv"]:
            if "{" in a:
                errs.append(f"{r['id']}: 参数模板未展开 {a}")
    kinds = {}
    for r in m["items"]:
        kinds[r["exec_kind"]] = kinds.get(r["exec_kind"], 0) + 1
    print(f"矩阵 {MATRIX.name}：{m['meta']['total_raw']} → {m['meta']['total_clean']} 项，"
          f"执行粒度 {kinds}")
    units = build_units([r for r in m["items"] if r["exec_kind"] != "evidence"])
    n_case = sum(1 for u in units if u["kind"] == "case")
    n_script = sum(1 for u in units if u["kind"] == "script")
    print(f"可执行单元 {len(units)} 个（case 单元 {n_case}、script 单元 {n_script}，"
          f"覆盖 {sum(len(u['items']) for u in units)} 项）")
    for e in errs:
        print("✗", e)
    print("SELFTEST " + ("PASS" if not errs else f"FAIL {len(errs)} 项"))
    return 0 if not errs else 1


def main() -> int:
    ap = argparse.ArgumentParser(description="去重回归矩阵执行器")
    ap.add_argument("--dim", help="按官方子能力过滤，如 A9,A1 或 B1")
    ap.add_argument("--branch", help="按官方维度过滤，如 模型能力,工具调用")
    ap.add_argument("--kind", help="按执行粒度过滤：case,script,evidence")
    ap.add_argument("--ids", help="只跑指定测试项 ID，逗号分隔")
    ap.add_argument("--limit", type=int, default=0, help="最多跑多少个执行单元（0=不限）")
    ap.add_argument("--include-evidence", action="store_true", help="把 evidence 档也列进回执（记 SKIP）")
    ap.add_argument("--url", default=os.environ.get("BASE_URL", "https://pinducloud.com.cn/v1"))
    ap.add_argument("--model", default=os.environ.get("MODEL", "kimi-k3.1-pro"))
    ap.add_argument("--channel", default=os.environ.get("CHANNEL", ""))
    ap.add_argument("--key", default="", help="不推荐：优先让脚本自己读环境变量")
    ap.add_argument("--timeout", type=int, default=180, help="脚本内部单请求超时")
    ap.add_argument("--unit-timeout", type=int, default=1800, help="单个执行单元总超时（含矩阵）")
    ap.add_argument("--python", default=sys.executable)
    ap.add_argument("--out-dir", default="results/G13")
    ap.add_argument("--out", default="", help="回执 JSON 路径；留空=reports/2026-12/item_matrix_<时间>.json")
    ap.add_argument("--no-render", action="store_true", help="只出回执 JSON，不渲染 HTML")
    ap.add_argument("--dry-run", action="store_true", help="只列计划，不发请求")
    ap.add_argument("--self-test", action="store_true", help="离线自检")
    args = ap.parse_args()

    if args.self_test:
        return self_test()

    m = load_matrix()
    items = select(m["items"], args)
    if not items:
        print("没有选中任何测试项：检查 --dim / --branch / --kind / --ids", file=sys.stderr)
        return 2
    units = build_units(items)
    if args.limit:
        units = units[:args.limit]
        keep = {id(r) for u in units for r in u["items"]}
        items = [r for r in items if id(r) in keep]

    out_dir = Path(args.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    args.out_dir = out_dir.as_posix()

    print(f"选中 {len(items)} 项 / {len(units)} 个执行单元"
          f"（dim={args.dim or 'ALL'} kind={args.kind or 'ALL'} dry_run={args.dry_run}）")
    results = []
    for i, u in enumerate(units, 1):
        res = run_unit(u, args)
        results.append(res)
        tag = {"PASS": "✓", "FAIL": "✗", "SKIP": "∅", "GATED": "⊘", "ERROR": "!"}[res["verdict"]]
        print(f"  [{i}/{len(units)}] {tag} {u['unit']:<38} {res['seconds']:>6.1f}s  {res['note'][:90]}")

    data = receipt_of(units, results, args)
    out = Path(args.out) if args.out else (
        ROOT / "reports" / "2026-12" / f"item_matrix_{datetime.now():%Y-%m-%d_%H%M%S}.json")
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(data, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
    print(f"回执 {out}  计数 {data['counts']}")

    if not args.no_render and RENDERER.exists():
        html = out.with_suffix(".html")
        rc = subprocess.call([args.python, str(RENDERER), str(out), "-o", str(html),
                              "--title", f"去重回归 · {args.model} · {args.dim or '全部'}",
                              "--heading", HEADING])
        if rc != 0:
            print("渲染失败（不影响回执）", file=sys.stderr)

    failed = data["counts"].get("FAIL", 0) + data["counts"].get("ERROR", 0)
    return 0 if failed == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
