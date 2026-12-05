#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""任务单（Task Ticket）—— 主代理建单 / 子代理按单执行 / 主代理验单。

解决的问题：任务下发后，子代理受上下文污染自行扩项（加基线、加复跑、加横向渠道、
顺手跑全量 30 例、顺手出 HTML 报告）。本工具用「白名单 + 上限 + 回执」把范围钉死：

  1. 主代理 `new`：把要测的内容写成一张任务单（用例逐条列明、脚本白名单、
     请求/时长上限、禁止项）。任务单是文件，子代理只读这张单，不读整段对话。
  2. 子代理 `run`：只执行单子里列明的用例。脚本不在白名单 / 用例数超限 /
     任务单被改过 —— 一律拒跑并记入回执，不会"自动降级为跑全量"。
  3. 主代理 `verify`：核对回执。跑齐、没多跑、没跑白名单外的脚本才算 PASS。

用法
----
主代理：
    python tools/ticket.py new --spec _tasks/spec.json      # 建单
    python tools/ticket.py list                             # 列出未验单的任务
    python tools/ticket.py show T-xxxx                      # 看单
    python tools/ticket.py verify T-xxxx                    # 验单（PASS/FAIL）
    python tools/ticket.py close T-xxxx                     # 收单归档

子代理：
    python tools/ticket.py show T-xxxx
    python tools/ticket.py run T-xxxx

spec.json 格式：
    {
      "role": "test",                     # test | query | office-clerk
      "goal": "一句话说明要回答什么问题",
      "deliverable": "回执 + 关键字段摘录，不生成 HTML",
      "cases": [
        {"id": "C1", "desc": "非流式 chat 1 次，取 usage 全字段",
         "script": "scripts/probe_count_token_failed.py",
         "args": ["--channel", "391", "--case", "control"]}
      ],
      "limits": {"max_cases": 1, "max_requests": 2, "max_minutes": 5},
      "forbidden": ["追加基线对照组", "复跑稳定性", "横向其他渠道", "并发压测", "生成 HTML"]
    }

约定
----
- 用例数不得超过 max_cases；不写则默认等于用例条数（即"列了几条就只能跑几条"）。
- 脚本必须落在该角色的允许目录内（见 ROLE_ROOTS），否则拒跑。
- 任务单建好后带 spec_sha256；任何字段被改动，run 与 verify 都会判定为被篡改。
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import random
import re
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TASKS = ROOT / "_tasks"

# 角色 → 允许执行的脚本前缀（相对工作区根的 posix 路径）
ROLE_ROOTS: dict[str, tuple[str, ...]] = {
    "test": (
        "compatibility_suite/",
        "replay_bench/",
        "scripts/",
        "probe_",
        "pin_channel_suite.py",
        "matrix_tier_runner.py",
    ),
    "query": ("scripts/",),
    # office-clerk 只做办公交付：不跑测试、不查日志，脚本一律不许挂。
    "office-clerk": (),
}

# 各角色的默认禁止项（主代理未显式声明时使用）
DEFAULT_FORBIDDEN: dict[str, list[str]] = {
    "test": [
        "追加基线对照组或复跑稳定性",
        "横向扩大其他渠道 / 其他模型",
        "把全量兼容性 30 例一起跑掉",
        "并发压测或长上下文场景",
        "生成 HTML 报告或 PDF",
    ],
    "query": [
        "无起止时间的裸查（会触发全表扫描）",
        "把原始日志整段倾倒进回复",
        "顺手导出 Excel / 生成报表",
    ],
    "office-clerk": [
        "顺手跑接口测试或日志查询",
        "交付未在 deliverable 中声明的文件格式",
    ],
}

DEFAULT_LIMITS = {"max_cases": None, "max_requests": 2, "max_minutes": 10}


# --------------------------------------------------------------------------- #
# 基础工具
# --------------------------------------------------------------------------- #
def now() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def die(msg: str, code: int = 1) -> "NoReturn":  # type: ignore[name-defined]
    print(f"ERROR {msg}", file=sys.stderr)
    raise SystemExit(code)


def ticket_path(ticket_id: str) -> Path:
    return TASKS / f"{ticket_id}.json"


def receipt_path(ticket_id: str) -> Path:
    return TASKS / f"{ticket_id}.receipt.json"


def load_json(path: Path) -> dict:
    if not path.exists():
        die(f"文件不存在：{path}")
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        die(f"JSON 解析失败 {path}: {exc}")


def write_json(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")


def digest(ticket: dict) -> str:
    """对不可变字段取哈希，用于检测任务单是否被改过。"""
    payload = {
        k: ticket.get(k)
        for k in ("role", "goal", "cases", "limits", "forbidden", "deliverable")
    }
    blob = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()[:32]


def rel(path: str) -> str:
    return path.replace("\\", "/").lstrip("./")


def script_allowed(role: str, script: str) -> bool:
    roots = ROLE_ROOTS.get(role, ())
    s = rel(script)
    return any(s == r or s.startswith(r) for r in roots)


def new_ticket_id(role: str) -> str:
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    return f"T-{stamp}-{role}-{random.randint(0x1000, 0xFFFF):04x}"


# --------------------------------------------------------------------------- #
# new
# --------------------------------------------------------------------------- #
def cmd_new(args: argparse.Namespace) -> int:
    spec = load_json(Path(args.spec))
    role = spec.get("role", "")
    if role not in ROLE_ROOTS:
        die(f"role 必须是 {sorted(ROLE_ROOTS)} 之一，收到：{role!r}")

    cases = spec.get("cases") or []
    if not cases and role != "office-clerk":
        die("cases 为空：任务单必须逐条列明要执行的用例，不允许开空白单")
    # office-clerk 只交文档、不跑脚本，允许 cases 为空（纯 deliverable 单）。

    for i, case in enumerate(cases, 1):
        cid = case.get("id") or f"C{i}"
        case["id"] = cid
        script = case.get("script")
        if not script:
            die(f"用例 {cid} 缺少 script")
        if not script_allowed(role, script):
            die(
                f"用例 {cid} 的脚本 {script} 不在 {role} 角色允许目录 "
                f"{ROLE_ROOTS[role]} 内"
            )
        if not (ROOT / script).exists():
            die(f"用例 {cid} 的脚本不存在：{script}")
        case.setdefault("args", [])
        case.setdefault("desc", "")

    limits = dict(DEFAULT_LIMITS)
    limits.update(spec.get("limits") or {})
    if not limits.get("max_cases"):
        limits["max_cases"] = len(cases)
    if len(cases) > limits["max_cases"]:
        die(f"用例 {len(cases)} 条，超过 max_cases={limits['max_cases']}")

    ticket = {
        "ticket_id": new_ticket_id(role),
        "role": role,
        "goal": spec.get("goal", ""),
        "deliverable": spec.get("deliverable", ""),
        "cases": cases,
        "allowed_scripts": sorted({rel(c["script"]) for c in cases}),
        "limits": limits,
        "forbidden": spec.get("forbidden") or DEFAULT_FORBIDDEN[role],
        "created_at": now(),
        "status": "issued",
    }
    ticket["spec_sha256"] = digest(ticket)

    path = ticket_path(ticket["ticket_id"])
    write_json(path, ticket)
    print(f"ISSUED {ticket['ticket_id']}")
    print(f"  角色      {role}")
    print(f"  目标      {ticket['goal']}")
    print(f"  用例      {len(cases)} 条 / 上限 {limits['max_cases']} 条")
    for c in cases:
        print(f"    {c['id']:<4} {rel(c['script'])} {' '.join(map(str, c['args']))}")
    print(f"  上限      最多 {limits['max_requests']} 次请求，{limits['max_minutes']} 分钟内")
    print(f"  单文件    {path.relative_to(ROOT)}")
    return 0


# --------------------------------------------------------------------------- #
# show / list
# --------------------------------------------------------------------------- #
def cmd_show(args: argparse.Namespace) -> int:
    t = load_json(ticket_path(args.ticket_id))
    print(json.dumps(t, ensure_ascii=False, indent=2))
    return 0


def cmd_list(args: argparse.Namespace) -> int:
    if not TASKS.exists():
        print("（还没有任何任务单）")
        return 0
    rows = []
    for p in sorted(TASKS.glob("T-*.json")):
        if p.name.endswith(".receipt.json"):
            continue
        try:
            t = json.loads(p.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            continue
        rc = receipt_path(t.get("ticket_id", "")).exists()
        rows.append((t.get("ticket_id", p.stem), t.get("role", "?"),
                     t.get("status", "?"), "有回执" if rc else "无回执", t.get("goal", "")))
    if not rows:
        print("（还没有任何任务单）")
        return 0
    for tid, role, st, rc, goal in rows:
        print(f"{tid:<32} {role:<7} {st:<8} {rc:<6} {goal[:40]}")
    return 0


# --------------------------------------------------------------------------- #
# run（子代理执行）
# --------------------------------------------------------------------------- #
def cmd_run(args: argparse.Namespace) -> int:
    path = ticket_path(args.ticket_id)
    ticket = load_json(path)

    if ticket.get("status") == "closed":
        die(f"任务单 {args.ticket_id} 已收单，不再执行")
    if ticket.get("spec_sha256") != digest(ticket):
        # 被改动过：拒跑，并留下痕迹
        receipt = {
            "ticket_id": args.ticket_id,
            "status": "blocked",
            "refusals": [{"reason": "任务单内容与签发时哈希不一致（疑似篡改或手改）"}],
            "started_at": now(),
            "finished_at": now(),
            "cases": [],
            "ran_cases": [],
            "ran_scripts": [],
        }
        write_json(receipt_path(args.ticket_id), receipt)
        die("任务单哈希校验失败：内容已被改动，拒绝执行", 2)

    role = ticket["role"]
    cases = ticket["cases"]
    limits = ticket["limits"]

    refusals: list[dict] = []
    if len(cases) > limits.get("max_cases", len(cases)):
        refusals.append({
            "reason": f"用例 {len(cases)} 条超过上限 {limits['max_cases']}",
        })
    for c in cases:
        s = rel(c["script"])
        if s not in ticket["allowed_scripts"]:
            refusals.append({"case": c["id"], "script": s,
                             "reason": "脚本不在本单白名单内"})
        elif not script_allowed(role, s):
            refusals.append({"case": c["id"], "script": s,
                             "reason": f"脚本不在 {role} 角色允许目录内"})
        elif not (ROOT / s).exists():
            refusals.append({"case": c["id"], "script": s, "reason": "脚本不存在"})

    receipt: dict = {
        "ticket_id": args.ticket_id,
        "role": role,
        "started_at": now(),
        "cases": [],
        "ran_cases": [],
        "ran_scripts": [],
        "refusals": refusals,
        "status": "running",
    }

    if refusals:
        receipt["status"] = "blocked"
        receipt["finished_at"] = now()
        write_json(receipt_path(args.ticket_id), receipt)
        print("REFUSED 执行被拒绝，以下条目不在任务单授权范围内：")
        for r in refusals:
            print(f"  - {r.get('case', '?')} {r.get('script', '')}: {r['reason']}")
        print("未执行任何用例。请回到主代理处重新签发任务单。")
        return 2

    log_dir = TASKS / args.ticket_id
    log_dir.mkdir(parents=True, exist_ok=True)
    budget_seconds = float(limits.get("max_minutes", 10)) * 60
    t_all = time.time()
    failed = 0

    for c in cases:
        s = rel(c["script"])
        argv = [sys.executable, str(ROOT / s), *[str(a) for a in c.get("args", [])]]
        remaining = budget_seconds - (time.time() - t_all)
        if remaining <= 1:
            receipt["cases"].append({
                "id": c["id"], "script": s, "args": c.get("args", []),
                "exit": None, "status": "skipped-budget",
                "reason": "总时长预算已耗尽",
            })
            failed += 1
            continue

        print(f"RUN  {c['id']}  {s} {' '.join(map(str, c.get('args', [])))}")
        t0 = time.time()
        try:
            proc = subprocess.run(
                argv, cwd=str(ROOT), capture_output=True, text=True,
                encoding="utf-8", errors="replace", timeout=remaining,
            )
            out = (proc.stdout or "") + (proc.stderr or "")
            entry = {
                "id": c["id"], "script": s, "args": c.get("args", []),
                "exit": proc.returncode,
                "status": "ok" if proc.returncode == 0 else "nonzero-exit",
                "duration": round(time.time() - t0, 2),
            }
            if proc.returncode != 0:
                failed += 1
        except subprocess.TimeoutExpired:
            out = ""
            entry = {
                "id": c["id"], "script": s, "args": c.get("args", []),
                "exit": None, "status": "timeout",
                "duration": round(time.time() - t0, 2),
            }
            failed += 1

        log_file = log_dir / f"{c['id']}.log"
        log_file.write_text(out, encoding="utf-8", errors="replace")
        entry["log"] = str(log_file.relative_to(ROOT)).replace("\\", "/")
        entry["stdout_tail"] = out[-1500:]
        receipt["cases"].append(entry)
        receipt["ran_cases"].append(c["id"])
        if s not in receipt["ran_scripts"]:
            receipt["ran_scripts"].append(s)
        print(f"     -> exit={entry['exit']} status={entry['status']} "
              f"{entry['duration']}s  log={entry['log']}")

    receipt["status"] = "done"
    receipt["finished_at"] = now()
    receipt["total_duration"] = round(time.time() - t_all, 2)
    receipt["failed_cases"] = failed
    write_json(receipt_path(args.ticket_id), receipt)

    print("-" * 66)
    print(f"DONE {args.ticket_id}  用例 {len(receipt['ran_cases'])}/{len(cases)}，"
          f"失败 {failed}，耗时 {receipt['total_duration']}s")
    print(f"回执 {receipt_path(args.ticket_id).relative_to(ROOT)}")
    return 0 if failed == 0 else 1


# --------------------------------------------------------------------------- #
# verify（主代理核验回执）
# --------------------------------------------------------------------------- #
def cmd_verify(args: argparse.Namespace) -> int:
    tid = args.ticket_id
    ticket = load_json(ticket_path(tid))
    rc_path = receipt_path(tid)
    problems: list[str] = []

    if ticket.get("spec_sha256") != digest(ticket):
        problems.append("任务单内容与签发时不一致（被改动过）")
    if not rc_path.exists():
        problems.append("没有回执文件，子代理未按单执行")
        receipt: dict = {}
    else:
        receipt = load_json(rc_path)

    if receipt:
        if receipt.get("status") == "blocked":
            problems.append("回执状态 blocked：执行时被拒绝")
            for r in receipt.get("refusals") or []:
                problems.append(f"  拒绝项：{r.get('case', '?')} {r.get('reason')}")
        elif receipt.get("status") != "done":
            problems.append(f"回执状态异常：{receipt.get('status')}")

        declared = {c["id"] for c in ticket["cases"]}
        ran = set(receipt.get("ran_cases") or [])
        missing = declared - ran
        extra = ran - declared
        if missing:
            problems.append(f"漏跑用例：{sorted(missing)}")
        if extra:
            problems.append(f"跑了任务单未列出的用例：{sorted(extra)}（扩项）")

        allowed = set(ticket["allowed_scripts"])
        used = set(receipt.get("ran_scripts") or [])
        outside = used - allowed
        if outside:
            problems.append(f"执行了白名单外的脚本：{sorted(outside)}（扩项）")

        for c in receipt.get("cases") or []:
            if c.get("status") == "timeout":
                problems.append(f"用例 {c['id']} 超时")
            elif c.get("status") == "skipped-budget":
                problems.append(f"用例 {c['id']} 因预算耗尽未执行")
            elif c.get("exit") not in (0, None):
                problems.append(f"用例 {c['id']} 退出码 {c['exit']}（脚本自身报错）")
            if not (ROOT / (c.get("log") or "x")).exists():
                problems.append(f"用例 {c['id']} 缺少日志文件")

    print("=" * 66)
    print(f"验单 {tid}  角色 {ticket['role']}  目标 {ticket['goal'][:50]}")
    for c in ticket["cases"]:
        print(f"  声明 {c['id']:<4} {rel(c['script'])} {' '.join(map(str, c.get('args', [])))}")
    if receipt.get("cases"):
        for c in receipt["cases"]:
            print(f"  实跑 {c['id']:<4} exit={c.get('exit')} {c.get('status')} "
                  f"{c.get('duration', '?')}s")
    if problems:
        print("-" * 66)
        for p in problems:
            print(f"  !! {p}")
        print("VERDICT=FAIL")
        print("不得把该回执当作结论使用；扩项的部分必须丢弃并要求重新签单。")
        return 1

    print("-" * 66)
    print("VERDICT=PASS")
    print("用例齐、无扩项、无白名单外脚本。可据此整合结论。")
    return 0


def cmd_close(args: argparse.Namespace) -> int:
    path = ticket_path(args.ticket_id)
    t = load_json(path)
    t["status"] = "closed"
    t["closed_at"] = now()
    write_json(path, t)
    print(f"CLOSED {args.ticket_id}")
    return 0


# --------------------------------------------------------------------------- #
def main() -> int:
    ap = argparse.ArgumentParser(
        description="任务单：主代理建单 / 子代理按单执行 / 主代理验单",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=__doc__,
    )
    sub = ap.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("new", help="建单（主代理）")
    p.add_argument("--spec", required=True, help="spec.json 路径")
    p.set_defaults(func=cmd_new)

    p = sub.add_parser("show", help="查看任务单")
    p.add_argument("ticket_id")
    p.set_defaults(func=cmd_show)

    p = sub.add_parser("list", help="列出任务单")
    p.set_defaults(func=cmd_list)

    p = sub.add_parser("run", help="按单执行（子代理）")
    p.add_argument("ticket_id")
    p.set_defaults(func=cmd_run)

    p = sub.add_parser("verify", help="验单（主代理）")
    p.add_argument("ticket_id")
    p.set_defaults(func=cmd_verify)

    p = sub.add_parser("close", help="收单归档")
    p.add_argument("ticket_id")
    p.set_defaults(func=cmd_close)

    ns = ap.parse_args()
    return ns.func(ns)


if __name__ == "__main__":
    sys.exit(main())
