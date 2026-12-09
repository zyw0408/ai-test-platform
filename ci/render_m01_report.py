# -*- coding: utf-8 -*-
"""渲染模块 01（思考开关）执行报告：按「测试项 → 用例号」排序，测试项即 M01-Cxx / M01-Mxx / M01-Rxx / M01-Xxx。

用法：
    python ci/render_m01_report.py --result reports/2026-12/166_m01_thinking_result_v3.json \
        --out reports/2026-12/166_m01_thinking.html [--baseline ci/baselines/m01_channel166_kimi-k3.1-pro.json]

排序口径：section(C/M/R/X) → 用例号数字；组内再按级别。不按字母序，避免 M01-C10 排到 M01-C2 前面。
"""
import argparse
import html
import io
import json
import re
from collections import Counter, OrderedDict
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_SPEC = ROOT / "ci" / "cases" / "m01_thinking.json"

SECTION_TITLE = OrderedDict([
    ("C", ("一、Chat Completions · /v1/chat/completions", "原生字段 reasoning_effort；thinking / enable_thinking / 顶层 reasoning_effort 都是探针")),
    ("M", ("二、Anthropic Messages · /anthropic/v1/messages", "原生 thinking{budget_tokens}；强度走 output_config.effort")),
    ("R", ("三、Responses · /v1/responses", "原生 reasoning.effort；控制类字段多为非原生，静默忽略")),
    ("X", ("四、组合面 · 思考 × 工具 / JSON / Partial / 截断", "不只「能调工具」，要断言入参值来自推理；冲突组合应 400")),
])

RULE_CN = {
    "MUST_400": ("400 拒绝", "bad"),
    "MUST_200_THINK": ("200 + 思考 + 正文", "good"),
    "MUST_NOT_THINK": ("允许 4xx；200 须仍思考", "warn"),
    "MUST_LENIENT": ("400 拒绝 或 200+仍思考（静默忽略可接受）", "warn"),
    "MUST_200_TOOL": ("200 + 工具调用 + 思考", "good"),
    "MUST_ARG_VALUE": ("200 + 工具入参值正确 + 思考", "good"),
    "MUST_TRUNCATE_HONEST": ("200 + 诚实 length；静默空响应=失败", "warn"),
    "MUST_200_JSON": ("200 + 合法 JSON + 思考", "good"),
    "MUST_TIERS_MONOTONIC": ("三档都被接受（顺序仅记录）", "tier"),
    "RECORD": ("只记录，不判", "rec"),
    "RECORD_THINK_SWITCH": ("只记录：400 / 200+思考 / 200+思考被关", "rec"),
}

VERDICT_CN = {"PASS": "通过", "FAIL": "失败", "RECORD": "记录", "DIFF": "基线差异", "SKIP": "未跑"}


def esc(s) -> str:
    return html.escape(str(s))


def sec_of(cid: str) -> str:
    m = re.match(r"M01-([CMRX])\d+", cid)
    return m.group(1) if m else "X"


def num_of(cid: str) -> int:
    m = re.search(r"(\d+)$", cid)
    return int(m.group(1)) if m else 0


def sort_key(cid: str):
    order = {"C": 0, "M": 1, "R": 2, "X": 3}
    return (order.get(sec_of(cid), 9), num_of(cid), cid)


def load(path):
    return json.load(io.open(path, encoding="utf-8"))


def diff_line(diffs):
    if not diffs:
        return ""
    return "<br>".join("Δ " + esc(d) for d in diffs)


def render(spec, result, baseline=None) -> str:
    cases = {c["id"]: c for c in spec["cases"]}
    recs = {r["id"]: r for r in result["cases"]}
    base = (baseline or {}).get("cases") or {}

    cnt = Counter(r["verdict"] for r in result["cases"])
    total = len(result["cases"])
    reqs = result.get("requests") or 0
    elapsed = result.get("elapsed_sec") or 0
    model = result.get("model") or "-"
    base_url = (result.get("base") or "-").replace("https://", "").replace("/v1", "")
    when = result.get("started") or datetime.now().strftime("%Y-%m-%d %H:%M")
    budget = result.get("budget") or {}
    cap_mt = budget.get("max_tokens")
    cap_th = budget.get("think_budget")

    by_sec = OrderedDict((k, []) for k in SECTION_TITLE)
    for cid in sorted(cases, key=sort_key):
        by_sec[sec_of(cid)].append(cid)

    cards = [
        ("用例", total, "muted"),
        ("通过", cnt.get("PASS", 0), "good"),
        ("记录", cnt.get("RECORD", 0), "warn"),
        ("基线差异", cnt.get("DIFF", 0), "warn"),
        ("失败", cnt.get("FAIL", 0), "bad"),
        ("请求数", reqs, "muted"),
        ("耗时", f"{elapsed:.0f}s", "muted"),
    ]
    card_html = "".join(
        f'<div class="card {cls}"><div class="k">{esc(k)}</div><div class="v">{esc(v)}</div></div>'
        for k, v, cls in cards)

    rows_html = []
    for sec, (title, sub) in SECTION_TITLE.items():
        ids = by_sec.get(sec) or []
        if not ids:
            continue
        ok = sum(1 for i in ids if recs.get(i, {}).get("verdict") == "PASS")
        rows_html.append(
            f'<tr class="sec"><td colspan="6"><span class="sname">{esc(title)}</span>'
            f'<span class="ssub">{esc(sub)}</span>'
            f'<span class="scnt">{len(ids)} 条 · 通过 {ok}</span></td></tr>')
        for cid in ids:
            c = cases[cid]
            r = recs.get(cid) or {}
            v = r.get("verdict", "SKIP")
            rule_txt, rule_cls = RULE_CN.get(c["rule"], (c["rule"], "muted"))
            modes = (r.get("modes") or {})
            detail = []
            for mk in ("ns", "s"):
                m = modes.get(mk) or {}
                if not m:
                    continue
                det = (m.get("detail") or "").strip()
                wrap = "ok" if m.get("verdict") in ("PASS", "RECORD") else "ng"
                detail.append(f'<div class="d {wrap}"><b>{"非流式" if mk == "ns" else "流式"}</b> {esc(det)}</div>')
            dl = diff_line(r.get("diffs"))
            if dl:
                detail.append(f'<div class="d ng"><b>基线</b> {dl}</div>')
            rows_html.append(
                f'<tr class="r-{v.lower()}">'
                f'<td class="cid">{esc(cid)}</td>'
                f'<td class="lv">{esc(c.get("level"))}</td>'
                f'<td class="ti">{esc(c.get("title"))}</td>'
                f'<td class="ru {rule_cls}">{esc(rule_txt)}</td>'
                f'<td class="vd"><span class="tag {v.lower()}">{esc(VERDICT_CN.get(v, v))}</span></td>'
                f'<td class="dt">{"".join(detail)}</td>'
                f'</tr>')

    rule_cnt = Counter(c["rule"] for c in spec["cases"])
    rule_html = "".join(
        f'<li><b>{esc(RULE_CN.get(r, (r, ""))[0])}</b> <span class="mono">{esc(r)}</span> ×{n}</li>'
        for r, n in rule_cnt.most_common())

    return f"""<!DOCTYPE html>
<html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>渠道 {esc(base_url)} · 模块 01 思考开关执行报告</title>
<style>
  :root {{ --bg:#0d1117; --panel:#161b22; --line:#21262d; --fg:#e6edf3; --dim:#8b949e;
          --good:#3fb950; --warn:#d29922; --bad:#f85149; --acc:#58a6ff; }}
  * {{ box-sizing:border-box; }}
  body {{ margin:0; background:var(--bg); color:var(--fg);
         font:14px/1.55 "Segoe UI","Microsoft YaHei",system-ui,sans-serif; }}
  header {{ padding:22px 32px 18px; border-bottom:1px solid var(--line); background:linear-gradient(180deg,#161b22,#0d1117); }}
  h1 {{ margin:0 0 6px; font-size:19px; font-weight:650; }}
  .meta {{ color:var(--dim); font-size:12.5px; }}
  .meta b {{ color:var(--fg); font-weight:600; }}
  .cards {{ display:flex; gap:10px; padding:16px 32px 4px; flex-wrap:wrap; }}
  .card {{ min-width:92px; padding:9px 13px; border:1px solid var(--line); border-radius:8px; background:var(--panel); }}
  .card .k {{ color:var(--dim); font-size:11.5px; }}
  .card .v {{ font-size:19px; font-weight:650; margin-top:1px; }}
  .card.good .v {{ color:var(--good); }} .card.warn .v {{ color:var(--warn); }}
  .card.bad .v {{ color:var(--bad); }}
  main {{ padding:14px 32px 40px; }}
  table {{ width:100%; border-collapse:collapse; table-layout:fixed; }}
  th,td {{ text-align:left; vertical-align:top; padding:8px 10px; border-bottom:1px solid var(--line); }}
  th {{ color:var(--dim); font-size:11.5px; font-weight:500; background:var(--panel); position:sticky; top:0; }}
  col.c1 {{ width:92px; }} col.c2 {{ width:44px; }} col.c3 {{ width:250px; }}
  col.c4 {{ width:210px; }} col.c5 {{ width:72px; }}
  .cid {{ font-family:ui-monospace,Consolas,monospace; font-size:12.5px; color:var(--acc); }}
  .lv {{ color:var(--dim); font-size:12px; }} .ti {{ font-size:13px; }}
  .ru {{ font-size:11.5px; color:var(--dim); }}
  .ru.good {{ color:var(--good); }} .ru.bad {{ color:var(--bad); }} .ru.warn {{ color:var(--warn); }}
  tr.sec td {{ background:#12171f; padding:12px 10px 8px; border-bottom:1px solid var(--line); }}
  .sname {{ font-weight:650; font-size:13.5px; }}
  .ssub {{ color:var(--dim); font-size:11.5px; margin-left:10px; }}
  .scnt {{ float:right; color:var(--dim); font-size:11.5px; }}
  .tag {{ display:inline-block; padding:1px 8px; border-radius:10px; font-size:11.5px; border:1px solid; }}
  .tag.pass {{ color:var(--good); border-color:#1c4527; background:#0f2417; }}
  .tag.record {{ color:var(--warn); border-color:#4a3a12; background:#241d0c; }}
  .tag.diff {{ color:var(--warn); border-color:#4a3a12; background:#241d0c; }}
  .tag.fail {{ color:var(--bad); border-color:#5a1d1d; background:#2a1010; }}
  .tag.skip {{ color:var(--dim); border-color:var(--line); }}
  .dt {{ font-size:12px; color:#c9d1d9; }}
  .d {{ margin:1px 0; }} .d.ok b {{ color:var(--good); }} .d.ng b {{ color:var(--bad); }}
  tr.r-fail {{ background:#1a1010; }} tr.r-diff {{ background:#1a160c; }}
  .legend {{ margin:22px 0 8px; color:var(--dim); font-size:11.5px; }}
  .legend ul {{ margin:6px 0 0; padding-left:18px; }}
  .mono {{ font-family:ui-monospace,Consolas,monospace; font-size:11px; }}
</style></head>
<body>
<header>
  <h1>渠道 {esc(base_url)} · 模块 01「思考开关」执行报告 · 模型 <b>{esc(model)}</b></h1>
  <div class="meta">跑批完成 <b>{esc(when)}</b>（耗时 {elapsed:.0f}s） ｜ 金基线 <b>{esc(Path(result.get("baseline") or "-").name)}</b>
    ｜ 并发 <b>{esc(result.get("concurrency"))}</b> ｜ max_tokens ≤ <b>{esc(cap_mt if cap_mt else "不注入")}</b>
    ｜ think ≤ <b>{esc(cap_th if cap_th else "不注入")}</b> ｜ 排序：测试项 → 用例号</div>',
</header>
<div class="cards">{card_html}</div>
<main>
<table>
  <colgroup><col class="c1"><col class="c2"><col class="c3"><col class="c4"><col class="c5"><col></colgroup>
  <thead><tr><th>用例号</th><th>级别</th><th>标题</th><th>判据</th><th>结果</th><th>断言详情（非流式 / 流式）</th></tr></thead>
  <tbody>{"".join(rows_html)}</tbody>
</table>
<div class="legend">
  <b>判据分布</b><ul>{rule_html}</ul>
  <b>读法</b>：通过＝判据成立；记录＝该组合官方允许"静默忽略/不做保证"，只落证据不下结论；基线差异＝与 166 金基线签名不一致（正文有无、finish 这类抖动已排除在比较之外）。
</div>
</main>
</body></html>
"""


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--result", required=True, help="m01_thinking_switch.py 的回执 json")
    ap.add_argument("--spec", default=str(DEFAULT_SPEC))
    ap.add_argument("--baseline", default=None)
    ap.add_argument("--out", required=True, help="输出 HTML")
    a = ap.parse_args(argv)

    spec = load(a.spec)
    result = load(a.result)
    baseline = load(a.baseline) if a.baseline else None
    out = Path(a.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(render(spec, result, baseline), encoding="utf-8", newline="\n")
    print(f"报告 → {out}（{out.stat().st_size} 字节，{len(result['cases'])} 条用例）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
