#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""准入测试项 HTML 台账：按官方文档能力口径分类 + 准入范围判定 + 待生成脚本。

三块内容：
  1. 覆盖矩阵 —— 官方 27 个（含端点类）子能力 × 准入用例数 × 状态
  2. 分域明细 —— 只列「进准入」的测试项（剔除项单独一块，可追溯）
  3. 缺口与待生成 —— 官方要求但仓里没有用例的，以及已生成/待生成的补测脚本

数据源：ci/item_matrix.json（全量扫描去重）+ ci/admission_scope.py（准入裁决）。

用法：
    python ci/render_admission_catalog.py
    python ci/render_admission_catalog.py --all      # 不按准入过滤，列全量 416 项
    python ci/render_admission_catalog.py --self-test
"""

from __future__ import annotations

import argparse
import html
import json
import re
import sys
from collections import Counter, OrderedDict
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(Path(__file__).resolve().parent))

from admission_scope import (  # noqa: E402
    ADMISSION, DROP_FILE, DROP_SCOPE, GEN_PLAN, KEEP, KEEP_CASE, classify, file_rollup,
)

DEFAULT_MATRIX = ROOT / "ci" / "item_matrix.json"
DEFAULT_OUT = ROOT / "reports" / "2026-12" / "准入测试项_官方分类.html"

OFFICIAL = [
    ("A1", "思考模式", "模型能力", "K3 系列恒开思考、默认 Preserved Thinking；K2.6 thinking.type 默认 enabled 可改 disabled，thinking.keep 可取 all；K2.7-code 仅 enabled"),
    ("A2", "推理强度", "模型能力", "顶层 reasoning_effort 取 low/high/max，K3 默认 max；K3 不接受 thinking 参数"),
    ("A3", "多轮对话", "模型能力", "messages 内回传 assistant 历史，多轮上下文连续"),
    ("A4", "流式输出", "模型能力", "stream=true 走 SSE，逐 chunk 下发，usage 在收尾帧"),
    ("A5", "多模态输入", "模型能力", "图片仅支持 base64 data URI 或 Files 的 file_id，不支持外链 URL"),
    ("A6", "Structured Output", "模型能力", "response_format 三档 text / json_object / json_schema，json_schema 需严格按 schema 出参"),
    ("A7", "JSON Mode", "模型能力", "response_format=json_object，输出可解析 JSON"),
    ("A8", "Partial Mode", "模型能力", "partial=true 只能挂在最后一条 assistant 消息上，不可与 json_object 同用"),
    ("A9", "上下文缓存", "模型能力", "prompt_cache_options.mode 仅 implicit；ttl 仅 5m/1h；传 prompt_cache_breakpoint 直接 400；缓存按组织隔离、不可手动清除"),
    ("B1", "Chat Completions", "API 接口", "POST /v1/chat/completions，OpenAI 兼容主协议"),
    ("B2", "Responses", "API 接口", "POST /v1/responses，OpenAI 新协议"),
    ("B3", "Messages", "API 接口", "POST /anthropic/v1/messages，Anthropic 兼容协议"),
    ("C1", "自定义工具调用", "工具调用", "tools=[{type:function}]，服务端返回 tool_calls，客户端回传 role:tool 结果"),
    ("C2", "tool_choice 约束", "工具调用", "auto / none / required / 指定函数四档；allowed_tools 需思考模式配合"),
    ("C3", "动态加载工具", "工具调用", "工具按需延迟加载（deferred tool loading）"),
    ("C4", "官方内置工具", "工具调用", "官方托管的内置工具，无需客户端实现"),
    ("C5", "联网搜索端点", "工具调用", "POST /v1/tools/search（Basic）与 /v1/tools/search_pro（Pro）"),
    ("C6", "网页抓取端点", "工具调用", "POST /v1/tools/fetch，返回网页正文"),
    ("D1", "文件问答 Files", "核心工作流", "POST /v1/files 上传取 file_id，再在 messages 里引用"),
    ("D2", "Batch API", "核心工作流", "POST /v1/batches 提交 jsonl，输入 ≤100MB，custom_id 唯一，比在线省 40%"),
    ("D3", "自动断线重连", "核心工作流", "长任务断流后按 last-event-id 续传，不重复计费"),
    ("D4", "控制台批量推理", "核心工作流", "控制台侧批量任务入口（非 API，准入只登记不自动跑）"),
    ("D5", "Token 计算", "核心工作流", "POST /v1/tokenizers/estimate-token-count 预估入参 token"),
    ("E1", "生态集成", "生态集成", "Kimi Code CLI / Claude Code / OpenClaw / MCP 客户端等接入形态"),
    ("F1", "调试运维", "调试运维", "Playground、组织 Key、Admin API、日志对账入口"),
    ("G1", "时延与吞吐", "性能与容量", "TTFT P50 ≤8s、P95 <30s；TPOT P50 <30ms、P95 ≤45ms（官方自测基线）"),
    ("G2", "容量与并发", "性能与容量", "32k~300k 入参、TPM 打满、并发下不 5xx、缓存命中 ≥60%"),
]

GAP_NOTES = {
    "C4": "0 项 → 已生成 admission_suite/c4_builtin_tools.py 补测",
    "C6": "0 项 → 已生成 admission_suite/c6_web_fetch.py 补测",
    "D2": "0 项（唯一那项是证据回放，不可执行）→ 已生成 admission_suite/d2_batch_api.py 补测",
    "D3": "0 项 → 已生成 admission_suite/d3_stream_resume.py 补测",
    "D4": "0 项：控制台人工操作，口径上不纳入自动准入",
    "E1": "0 项：生态集成（CLI/MCP）不在模型能力准入面，仅登记",
    "F1": "0 项：原有两条是渠道配置/节点亲和排查，属运维不属模型能力",
}
WEAK = {"A3": 1, "D1": 1, "C3": 2}

DOMAIN_ORDER = ["模型能力", "API 接口", "工具调用", "核心工作流", "生态集成", "调试运维", "性能与容量", "未归类"]
DOMAIN_DESC = {
    "模型能力": "官方 docs/features#模型能力 九项",
    "API 接口": "官方三协议端点",
    "工具调用": "官方 docs/features#工具调用，含端点类工具",
    "核心工作流": "文件问答 / 批量 / 续传 / token 计算",
    "生态集成": "CLI 与 MCP 接入形态",
    "调试运维": "控制台与 Admin 侧能力",
    "性能与容量": "准入必测，官方给的是自测基线值",
    "未归类": "参数校验 / 审核滤网 / 交叉检查等，官方文档无对应子能力",
}
DOMAIN_ANCHOR = {"模型能力": "model", "API 接口": "api", "工具调用": "tool", "核心工作流": "flow",
                 "生态集成": "eco", "调试运维": "ops", "性能与容量": "perf", "未归类": "misc"}
EXEC_LABEL = {"case": "按编号单跑", "script": "整脚本", "evidence": "仅静态样本"}
VERDICT_LABEL = {KEEP: "准入必跑", KEEP_CASE: "抽条准入", DROP_SCOPE: "不在准入", DROP_FILE: "建议归档"}
VERDICT_CLASS = {KEEP: "t-ok", KEEP_CASE: "t-mid", DROP_SCOPE: "t-thin", DROP_FILE: "t-gap"}


def clean_name(s: str) -> str:
    s = re.sub(r"\s+", "", str(s or "")).strip().replace("　", "")
    return s or "（未命名）"


def esc(s) -> str:
    return html.escape(str(s if s is not None else ""), quote=True)


def guess_proto(file: str, declared: str) -> str:
    if declared and declared != "未标注":
        return declared
    f = file.lower()
    if "three_protocol" in f:
        return "三协议"
    if "responses" in f:
        return "Responses"
    if "messages" in f or "anthropic" in f:
        return "Messages"
    return "Chat"


def status_of(n: int) -> tuple[str, str]:
    if n == 0:
        return "gap", "缺口"
    if n >= 10:
        return "ok", "充足"
    if n >= 3:
        return "mid", "一般"
    return "thin", "偏少"


def build(mat, admission_only: bool = True) -> dict:
    # 兼容两种输入：{"items": [...], "dropped": [...]} 或分类器直接吐出的 list
    all_items = mat["items"] if isinstance(mat, dict) else list(mat)
    dropped = (mat.get("dropped") if isinstance(mat, dict) else None) or []
    keep, cut, stats = classify(all_items)
    rows = [i for i in (keep if admission_only else all_items)]

    per_dim = Counter(i["dim"] for i in rows)
    per_dim_cut = Counter(i["dim"] for i in cut)
    per_file = Counter(i["file"] for i in rows)

    kept_by_key = {i["merge_key"]: i for i in all_items}
    dup_sources: dict[str, list[str]] = {}
    for d in dropped:
        k = d.get("merge_key")
        if k in kept_by_key:
            dup_sources.setdefault(k, []).append(d["file"])

    grouped: dict[str, list[dict]] = OrderedDict((c, []) for c, *_ in OFFICIAL)
    grouped["Z0"] = []
    for it in rows:
        grouped.setdefault(it["dim"], []).append(it)
    for k in grouped:
        grouped[k].sort(key=lambda x: (x["file"], str(x["id"]), x["name"]))

    sections = []
    for domain in DOMAIN_ORDER:
        dims = ([o for o in OFFICIAL if o[2] == domain] if domain != "未归类"
                else [("Z0", "参数/审核/其他", "未归类", "官方文档无对应子能力，需人工判读")])
        blocks = []
        for code, name, _d, note in dims:
            its = grouped.get(code, [])
            st, label = status_of(len(its))
            if code == "Z0":
                st, label = "mid", "待判读"
            if code in WEAK and 0 < len(its) < 3:
                st, label = "thin", "偏薄"
            blocks.append({
                "code": code, "name": name, "note": note, "count": len(its),
                "cut": per_dim_cut.get(code, 0), "status": st, "status_label": label,
                "items": [{
                    "id": it["id"] or "—", "name": clean_name(it["name"]),
                    "proto": guess_proto(it["file"], it["proto"]),
                    "exec": it["exec_kind"], "script": it["exec_script"].split("/")[-1],
                    "file": it["file"], "dup": it.get("merge_size", 1),
                    "dups": sorted(set(dup_sources.get(it["merge_key"], []))),
                } for it in its],
            })
        sections.append({"domain": domain, "desc": DOMAIN_DESC.get(domain, ""),
                         "blocks": blocks, "total": sum(b["count"] for b in blocks),
                         "cut": sum(b["cut"] for b in blocks),
                         "anchor": "sec-" + DOMAIN_ANCHOR[domain]})

    gaps = [b for s in sections for b in s["blocks"] if b["count"] == 0]
    covered = sum(1 for o in OFFICIAL if per_dim.get(o[0], 0) > 0)

    # 剔除清单：按脚本归并
    cut_rows = []
    for f, items in sorted(((f, [i for i in cut if i["file"] == f]) for f in {i["file"] for i in cut}),
                           key=lambda x: -len(x[1])):
        verdict, why, _ = ADMISSION.get(f, (DROP_SCOPE, "未登记", None))
        cut_rows.append({"file": f, "verdict": verdict, "why": why, "count": len(items),
                         "dims": ",".join(sorted({i["dim"] for i in items})),
                         "samples": [clean_name(i["name"])[:38] for i in items[:3]]})

    files = file_rollup(all_items)
    file_stat = Counter(r["verdict"] for r in files)

    gen = []
    for g in GEN_PLAN:
        p = ROOT / g["script"]
        gen.append(dict(g, exists=p.exists(), size=(p.stat().st_size if p.exists() else 0)))

    return {
        "all": all_items, "rows": rows, "cut": cut, "stats": stats,
        "sections": sections, "per_dim": per_dim, "per_dim_cut": per_dim_cut,
        "per_file": per_file, "gaps": gaps, "cut_rows": cut_rows,
        "covered": covered, "official_total": len(OFFICIAL),
        "exec": Counter(i["exec_kind"] for i in rows),
        "file_stat": file_stat, "files": files, "gen": gen,
        "dropped": dropped,
    }


CSS = """
:root{--bg:#0f1114;--panel:#171a1f;--panel2:#1d2127;--line:#2a2f37;--fg:#e6e9ee;--mut:#8b949e;
--ok:#3fb950;--mid:#d29922;--thin:#db6d28;--gap:#f85149;--acc:#58a6ff}
*{box-sizing:border-box}
body{margin:0;background:var(--bg);color:var(--fg);font:14px/1.6 -apple-system,"Segoe UI","Microsoft YaHei",sans-serif}
.wrap{max-width:1280px;margin:0 auto;padding:28px 24px 64px}
.hero{background:linear-gradient(135deg,#1b2430,#141a21 60%);border:1px solid var(--line);border-radius:14px;padding:22px 26px}
h1{margin:0 0 6px;font-size:24px;letter-spacing:.3px}
.sub{color:var(--mut);font-size:13px}
.cards{display:flex;flex-wrap:wrap;gap:12px;margin:18px 0 6px}
.card{background:var(--panel);border:1px solid var(--line);border-radius:10px;padding:12px 16px;min-width:150px}
.card .k{color:var(--mut);font-size:12px}
.card .v{font-size:24px;font-weight:600;margin-top:2px}
.card .v small{font-size:12px;color:var(--mut);font-weight:400;margin-left:4px}
nav{display:flex;flex-wrap:wrap;gap:8px;margin:18px 0 26px}
nav a{color:var(--fg);text-decoration:none;background:var(--panel2);border:1px solid var(--line);
border-radius:999px;padding:5px 13px;font-size:13px}
nav a:hover{border-color:var(--acc);color:var(--acc)}
h2{font-size:18px;margin:34px 0 4px;padding-bottom:8px;border-bottom:1px solid var(--line)}
h2 .cnt{color:var(--acc);font-weight:600}
.domdesc{color:var(--mut);font-size:12.5px;margin:6px 0 14px}
table{width:100%;border-collapse:collapse;background:var(--panel);border:1px solid var(--line);
border-radius:10px;overflow:hidden;font-size:13px}
th{background:var(--panel2);text-align:left;padding:9px 12px;color:var(--mut);font-weight:600;font-size:12px;white-space:nowrap}
td{padding:9px 12px;border-top:1px solid var(--line);vertical-align:top}
tr:hover td{background:#1a1f26}
.mono{font-family:ui-monospace,Consolas,monospace;font-size:12px;color:#c9d1d9}
.tag{display:inline-block;border-radius:5px;padding:1px 7px;font-size:11.5px;white-space:nowrap;border:1px solid}
.t-ok{color:var(--ok);border-color:#1f4d2a;background:#122417}
.t-mid{color:var(--mid);border-color:#4d3a12;background:#241d0f}
.t-thin{color:var(--thin);border-color:#4d2a12;background:#24160f}
.t-gap{color:var(--gap);border-color:#4d1f1f;background:#241313}
.t-case{color:#7ee787;border-color:#1f4d2a;background:#122417}
.t-script{color:#d2a8ff;border-color:#3c2a52;background:#1d1526}
.t-evidence{color:var(--mut);border-color:#2f353d;background:#191d22}
.t-proto{color:#79c0ff;border-color:#1f3a4d;background:#12202b}
details{background:var(--panel);border:1px solid var(--line);border-radius:10px;margin:10px 0;overflow:hidden}
details>summary{cursor:pointer;padding:12px 16px;font-weight:600;list-style:none;display:flex;align-items:center;gap:10px;flex-wrap:wrap}
details>summary::-webkit-details-marker{display:none}
details>summary:before{content:"▸";color:var(--mut);transition:.15s}
details[open]>summary:before{transform:rotate(90deg)}
details>summary .code{font-family:ui-monospace,Consolas,monospace;color:var(--acc)}
details>summary .note{color:var(--mut);font-weight:400;font-size:12px}
details table{border:0;border-radius:0}
.body{padding:0 0 6px}
.gapbox{background:#1e1416;border:1px solid #4d1f1f;border-radius:10px;padding:14px 18px;margin:12px 0}
.gapbox h3{margin:0 0 8px;font-size:14px;color:var(--gap)}
.gapbox ul{margin:0;padding-left:20px;color:#e6b8b8;font-size:13px}
.gapbox li{margin:3px 0}
.genbox{background:#101d16;border:1px solid #1f4d2a;border-radius:10px;padding:6px 0;margin:12px 0}
footer{margin-top:40px;color:var(--mut);font-size:12px;border-top:1px solid var(--line);padding-top:14px}
"""


def render(d: dict, matrix_path: Path, admission_only: bool) -> str:
    P: list[str] = []
    A = P.append
    cards = [
        (f"{d['stats']['keep']}", "准入测试项", f"全量 {len(d['all'])} 项已去重"),
        (f"{d['stats']['drop']}", "剔除项", "不在准入范围，可追溯"),
        (f"{d['file_stat'].get(KEEP,0)+d['file_stat'].get(KEEP_CASE,0)}", "准入脚本", f"全部 {len(d['files'])} 个脚本"),
        (f"{d['covered']}/{d['official_total']}", "官方子能力覆盖", f"缺口 {len(d['gaps'])} 项"),
        (f"{sum(1 for g in d['gen'] if g['exists'])}/{len(d['gen'])}", "补测脚本已生成", "缺口补测"),
        (f"{d['exec'].get('case',0)}", "可按编号单跑", "直接进流水线"),
    ]

    A("<!doctype html><html lang='zh-CN'><head><meta charset='utf-8'>")
    A("<meta name='viewport' content='width=device-width,initial-scale=1'>")
    A("<title>准入测试项 · 官方能力分类</title>")
    A(f"<style>{CSS}</style></head><body><div class='wrap'>")

    A("<div class='hero'>")
    A("<h1>中转站模型能力准入 · 测试项总表</h1>")
    A("<div class='sub'>分类口径 = 官方 docs/features（模型能力 / API 接口 / 工具调用 / 核心工作流 / 生态集成 / "
      "调试运维）+ 性能与容量；范围口径 = 只列「验证渠道能否交付该能力」的项，运营对账与一次性排障已剔除</div>")
    A("<div class='cards'>")
    for v, k, s in cards:
        A(f"<div class='card'><div class='k'>{esc(k)}</div><div class='v'>{esc(v)}<small>{esc(s)}</small></div></div>")
    A("</div></div>")

    A("<nav>")
    for s in d["sections"]:
        A(f"<a href='#{s['anchor']}'>{esc(s['domain'])} <span style='color:var(--mut)'>{s['total']}</span></a>")
    A("<a href='#gen'>待生成脚本</a><a href='#gaps'>官方缺口</a><a href='#cut'>剔除清单</a><a href='#matrix'>覆盖矩阵</a></nav>")

    # 覆盖矩阵
    A("<h2 id='matrix'>覆盖矩阵</h2>")
    A("<div class='domdesc'>用例数 = 进准入的项；剔除 = 同能力但判定不进准入的项（下面「剔除清单」可查是谁）。"
      "状态按用例数分档，偏薄/缺口会在「待生成脚本」里点名。</div>")
    A("<table><thead><tr><th>域</th><th>维度</th><th>官方子能力</th><th>官方口径要点</th>"
      "<th>用例</th><th>剔除</th><th>状态</th></tr></thead><tbody>")
    for code, name, dom, note in OFFICIAL:
        n = d["per_dim"].get(code, 0)
        s, label = status_of(n)
        if code in WEAK and 0 < n < 3:
            s, label = "thin", "偏薄"
        A(f"<tr><td>{esc(dom)}</td><td class='mono'>{esc(code)}</td><td>{esc(name)}</td>"
          f"<td style='color:var(--mut)'>{esc(note)}</td><td><b>{n}</b></td>"
          f"<td>{d['per_dim_cut'].get(code,0) or ''}</td>"
          f"<td><span class='tag t-{s}'>{label}</span></td></tr>")
    A("</tbody></table>")

    # 分域明细
    for s in d["sections"]:
        A(f"<h2 id='{s['anchor']}'>{esc(s['domain'])} <span class='cnt'>{s['total']}</span> 项")
        if s["cut"]:
            A(f" <span style='color:var(--mut);font-size:13px;font-weight:400'>（另 {s['cut']} 项已剔除）</span>")
        A("</h2>")
        A(f"<div class='domdesc'>{esc(s['desc'])}</div>")
        for b in s["blocks"]:
            open_attr = " open" if 0 < b["count"] <= 40 else ""
            cut_note = f" · 剔除 {b['cut']}" if b["cut"] else ""
            A(f"<details{open_attr}><summary><span class='code'>{esc(b['code'])}</span>"
              f"<span>{esc(b['name'])}</span>"
              f"<span class='tag t-{b['status']}'>{b['status_label']} · {b['count']}{cut_note}</span>"
              f"<span class='note'>{esc(b['note'])}</span></summary>")
            if not b["items"]:
                A("<div class='body' style='padding:4px 18px 14px;color:var(--mut)'>"
                  "准入集里没有对应这个子能力的用例，见「待生成脚本」。</div></details>")
                continue
            A("<div class='body'><table><thead><tr><th style='width:186px'>编号</th><th>测试项</th>"
              "<th style='width:88px'>协议</th><th style='width:104px'>执行</th>"
              "<th style='width:228px'>来源脚本</th></tr></thead><tbody>")
            for it in b["items"]:
                dup = (f"<span class='tag t-evidence' style='margin-left:6px'>重复×{it['dup']}</span>"
                       if it["dup"] > 1 else "")
                duptip = (" title='同能力另见：" + esc("、".join(it["dups"])) + "'" if it["dups"] else "")
                proto = it["proto"]
                ptag = (f"<span class='tag t-proto'>{esc(proto)}</span>" if proto and proto != "—"
                        else "<span style='color:#5a616b'>—</span>")
                iid = it["id"]
                idcell = (esc(iid) if len(iid) <= 34
                          else f"<span title='{esc(iid)}'>{esc(iid[:32])}…</span>")
                A(f"<tr><td class='mono' style='word-break:break-word'>{idcell}</td>"
                  f"<td{duptip}>{esc(it['name'][:96])}{dup}</td>"
                  f"<td>{ptag}</td>"
                  f"<td><span class='tag t-{it['exec']}'>{esc(EXEC_LABEL.get(it['exec'], it['exec']))}</span></td>"
                  f"<td class='mono' title='{esc(it['file'])}' style='word-break:break-all'>{esc(it['script'])}</td></tr>")
            A("</tbody></table></div></details>")

    # 待生成脚本
    A(f"<h2 id='gen'>补测脚本 <span class='cnt'>{sum(1 for g in d['gen'] if g['exists'])}/{len(d['gen'])}</span> 已生成</h2>")
    A("<div class='domdesc'>官方文档要求、但准入集里 0 用例或明显偏薄的子能力。这些不是「锦上添花」，"
      "是渠道换个实现就会踩的坑。</div>")
    A("<table><thead><tr><th style='width:56px'>维度</th><th style='width:170px'>能力</th>"
      "<th style='width:250px'>脚本</th><th>为什么要测 / 断言</th><th style='width:96px'>成本</th>"
      "<th style='width:86px'>状态</th></tr></thead><tbody>")
    for g in d["gen"]:
        st = ("<span class='tag t-ok'>已生成</span>" if g["exists"]
              else "<span class='tag t-gap'>待生成</span>")
        asrt = "".join(f"<div style='color:var(--mut);font-size:12px'>· {esc(a)}</div>" for a in g["asserts"])
        A(f"<tr><td class='mono'>{esc(g['dim'])}</td><td>{esc(g['cap'])}</td>"
          f"<td class='mono'>{esc(g['script'])}</td>"
          f"<td>{esc(g['why'])}{asrt}</td><td>{esc(g['cost'])}</td><td>{st}</td></tr>")
    A("</tbody></table>")

    # 官方缺口
    A(f"<h2 id='gaps'>官方要求、准入集里没有用例 <span class='cnt'>{len(d['gaps'])}</span> 项</h2>")
    A("<div class='gapbox'><h3>还没补上的洞</h3><ul>")
    for b in d["gaps"]:
        A(f"<li><b>{esc(b['code'])} {esc(b['name'])}</b> — {esc(GAP_NOTES.get(b['code'], b['note']))}</li>")
    A("</ul></div>")

    # 剔除清单
    A(f"<h2 id='cut'>剔除清单 <span class='cnt'>{d['stats']['drop']}</span> 项 / {len(d['cut_rows'])} 个脚本</h2>")
    A("<div class='domdesc'>「不在准入」= 权威工具但打的是运营/对账/抓包，文件保留不进流水线；"
      "「建议归档」= 一次性排障残骸，按根目录纪律应进 _attic/。</div>")
    A("<table><thead><tr><th style='width:250px'>脚本</th><th style='width:96px'>裁决</th>"
      "<th style='width:64px'>项数</th><th style='width:110px'>维度</th><th>理由 / 样例</th></tr></thead><tbody>")
    for r in d["cut_rows"]:
        A(f"<tr><td class='mono' style='word-break:break-all'>{esc(r['file'])}</td>"
          f"<td><span class='tag {VERDICT_CLASS[r['verdict']]}'>{VERDICT_LABEL[r['verdict']]}</span></td>"
          f"<td>{r['count']}</td><td class='mono' style='color:var(--mut)'>{esc(r['dims'])}</td>"
          f"<td>{esc(r['why'])}<div style='color:var(--mut);font-size:12px'>样例：{esc('、'.join(r['samples']))}</div></td></tr>")
    A("</tbody></table>")

    A(f"<footer>由 ci/render_admission_catalog.py 生成 · 数据源 {esc(matrix_path.name)}"
      f"（全量 {len(d['all'])} 项 / 合并 {len(d['dropped'])} 项）· 准入裁决口径见 ci/admission_scope.py"
      f" · 官方口径取自 platform.kimi.com/docs/features 与 Kimi-k3自测指导.md</footer>")
    A("</div></body></html>")
    return "".join(P)


def self_test(mat: dict) -> int:
    d = build(mat, True)
    fails = []
    declared = sum(b["count"] for s in d["sections"] for b in s["blocks"])
    if declared != len(d["rows"]):
        fails.append(f"分域计数 {declared} != 准入项 {len(d['rows'])}")
    if d["stats"]["keep"] + d["stats"]["drop"] != len(mat["items"]):
        fails.append("准入+剔除 != 全量")
    for s in d["sections"]:
        for b in s["blocks"]:
            if b["count"] != len(b["items"]):
                fails.append(f"{b['code']} 计数与明细不一致")
    # 剔除清单必须覆盖所有剔除项
    covered = sum(r["count"] for r in d["cut_rows"])
    if covered != d["stats"]["drop"]:
        fails.append(f"剔除清单 {covered} != 剔除项 {d['stats']['drop']}")
    print(f"全量 {len(mat['items'])} → 准入 {d['stats']['keep']} / 剔除 {d['stats']['drop']}；"
          f"补测脚本 {sum(1 for g in d['gen'] if g['exists'])}/{len(d['gen'])} 已生成；缺口 {len(d['gaps'])}")
    if fails:
        for f in fails:
            print("FAIL", f)
        return 1
    print("SELFTEST PASS")
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description="准入测试项 HTML 台账")
    ap.add_argument("--matrix", default=str(DEFAULT_MATRIX))
    ap.add_argument("--out", default=str(DEFAULT_OUT))
    ap.add_argument("--all", action="store_true", help="不按准入过滤，列全量")
    ap.add_argument("--self-test", action="store_true")
    args = ap.parse_args()

    mp = Path(args.matrix)
    if not mp.exists():
        print(f"找不到矩阵：{mp}（先跑 python ci/build_item_matrix.py）")
        return 2
    mat = json.loads(mp.read_text(encoding="utf-8"))
    if args.self_test:
        return self_test(mat)

    d = build(mat, not args.all)
    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(render(d, mp, not args.all), encoding="utf-8")
    print(f"HTML {out} ({out.stat().st_size/1024:.0f} KB, 准入 {d['stats']['keep']} 项 / "
          f"剔除 {d['stats']['drop']} 项 / 补测脚本 {sum(1 for g in d['gen'] if g['exists'])}-{len(d['gen'])})")
    return 0


if __name__ == "__main__":
    sys.exit(main())
