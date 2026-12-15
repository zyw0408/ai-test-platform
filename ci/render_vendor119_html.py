"""把 119 项验收回执 JSON 渲染成单文件 HTML（自带样式，无外部依赖）。

用法：
    python ci/render_vendor119_html.py reports/2026-12/354_official_baseline.json -o out.html

设计目标：一眼看出"每项这次观测到什么、和报告判定差在哪"，而不是堆日志。
颜色约定：PASS 绿 / FAIL 红 / REC 蓝（基线只录观测）/ GATED 灰 / SKIP 浅灰 / ERROR 橙。
"""
from __future__ import annotations

import argparse
import html
import json
import sys
from pathlib import Path

VERDICT_ZH = {
    "PASS": "达标",
    "FAIL": "未达标",
    "REC": "已记录",
    "GATED": "闸门未开",
    "SKIP": "跳过",
    "ERROR": "执行异常",
    "BLOCK": "阻断",
}

# 回执里 report_agreement 用的是中文词，渲染时折回英文枚举，好复用同一套配色
ZH_TO_EN = {"达标": "PASS", "未达标": "FAIL", "不适用": "SKIP", "受阻": "GATED"}


def norm_verdict(v) -> str:
    if v in VERDICT_ZH:
        return v
    return ZH_TO_EN.get(str(v or "").strip(), "REC")

CSS = """
:root { --bg:#0f1115; --panel:#171a21; --line:#262b36; --fg:#e6e8ee; --dim:#9aa4b2;
        --pass:#2ea043; --fail:#d1495b; --rec:#3b82f6; --gated:#6b7280; --skip:#4b5563; --err:#e08b00; }
* { box-sizing:border-box; }
body { margin:0; background:var(--bg); color:var(--fg);
       font:14px/1.6 -apple-system,"Segoe UI","Microsoft YaHei",sans-serif; }
header { padding:28px 32px 18px; border-bottom:1px solid var(--line); }
h1 { margin:0 0 6px; font-size:22px; font-weight:650; letter-spacing:.2px; }
.sub { color:var(--dim); font-size:13px; }
.cards { display:flex; flex-wrap:wrap; gap:12px; padding:20px 32px; }
.card { background:var(--panel); border:1px solid var(--line); border-radius:10px;
        padding:12px 16px; min-width:120px; }
.card .k { color:var(--dim); font-size:12px; }
.card .v { font-size:20px; font-weight:650; margin-top:2px; }
.wrap { padding:0 32px 40px; }
h2 { font-size:15px; margin:26px 0 10px; color:var(--dim); font-weight:600; }
table { width:100%; border-collapse:collapse; background:var(--panel);
        border:1px solid var(--line); border-radius:10px; overflow:hidden; }
th,td { text-align:left; padding:8px 10px; border-bottom:1px solid var(--line); vertical-align:top; }
th { background:#1d222b; color:var(--dim); font-weight:600; font-size:12px; position:sticky; top:0; }
tr:last-child td { border-bottom:none; }
td.id { font-family:ui-monospace,Consolas,monospace; white-space:nowrap; }
.tag { display:inline-block; padding:1px 8px; border-radius:999px; font-size:12px; font-weight:600; }
.t-PASS { background:rgba(46,160,67,.16); color:var(--pass); }
.t-FAIL { background:rgba(209,73,91,.16); color:var(--fail); }
.t-REC  { background:rgba(59,130,246,.16); color:var(--rec); }
.t-GATED{ background:rgba(107,114,128,.18); color:var(--gated); }
.t-SKIP { background:rgba(75,85,99,.18); color:var(--skip); }
.t-ERROR{ background:rgba(224,139,0,.16); color:var(--err); }
.diff { color:var(--fail); font-size:12px; }
.same { color:var(--dim); font-size:12px; }
code { font-family:ui-monospace,Consolas,monospace; font-size:12px; color:#c9d1d9;
       background:#11141a; padding:1px 5px; border-radius:4px; }
.mono { font-family:ui-monospace,Consolas,monospace; font-size:12px; color:#c9d1d9;
        max-width:520px; overflow-wrap:anywhere; }
details summary { cursor:pointer; color:var(--dim); font-size:12px; }
footer { color:var(--dim); font-size:12px; padding:0 32px 30px; }
"""


def esc(v) -> str:
    return html.escape("" if v is None else str(v))


def tag(verdict: str) -> str:
    v = verdict or "REC"
    return f'<span class="tag t-{esc(v)}">{esc(VERDICT_ZH.get(v, v))}</span>'


def short(v, n=180) -> str:
    s = "" if v is None else str(v)
    s = s.replace("\n", " ")
    return s[:n] + ("…" if len(s) > n else "")


def render_asserts(case: dict) -> str:
    rows = []
    for a in case.get("asserts") or []:
        ok = a.get("ok")
        mark = "OK" if ok else "NG"
        cls = "same" if ok else "diff"
        rows.append(
            f'<div class="{cls}">{mark} · <code>{esc(a.get("op"))}</code> '
            f'期望 <code>{esc(short(a.get("expect"), 60))}</code> '
            f'实得 <code>{esc(short(a.get("actual"), 90))}</code></div>'
        )
    return "".join(rows) or '<span class="same">（无断言，仅记录观测）</span>'


def main() -> int:
    ap = argparse.ArgumentParser(description="119 项回执 → HTML")
    ap.add_argument("receipt", help="回执 JSON 路径")
    ap.add_argument("-o", "--out", help="输出 HTML（默认与回执同名 .html）")
    ap.add_argument("--title", default="", help="标题前缀，默认用回执里的渠道/型号")
    ap.add_argument("--heading", default="119 项第三方接口验收",
                    help="标题后缀（主标题/浏览器标题都用它）；去重回归矩阵传「去重回归矩阵」")
    ap.add_argument("--inline-css", action="store_true",
                    help="样式内联（单文件、适合邮件）；给 Jenkins 看不要用，CSP 会拦内联样式")
    args = ap.parse_args()

    src = Path(args.receipt)
    data = json.loads(src.read_text(encoding="utf-8"))
    meta = data.get("meta") or {}
    counts = data.get("counts") or {}
    agree = data.get("report_agreement") or {}

    channel = meta.get("channel") or meta.get("ch")
    if not channel:
        import re as _re
        hit = _re.search(r"(\d{2,4})", src.name)
        channel = hit.group(1) if hit else "?"
    model = meta.get("model") or "?"
    base = meta.get("base_url") or ""
    mode = "官方基线（只录观测）" if data.get("overall") == "BASELINE" else "验收判定"
    title = args.title or f"渠道 {channel} · {model}"

    cases = data.get("cases") or []
    mismatch = agree.get("mismatch") or []
    agree_n = agree.get("agree")
    if agree_n is None and isinstance(agree.get("same"), int):
        agree_n = agree["same"]

    parts = [
        "<!doctype html><html lang='zh-CN'><head><meta charset='utf-8'>",
        f"<title>{esc(title)} · {esc(args.heading)}</title><style>{CSS}</style></head><body>",
        "<header>",
        f"<h1>{esc(title)} · {esc(args.heading)}</h1>",
        f"<div class='sub'>{esc(mode)} · 目标 {esc(base)} · 生成自 "
        f"<code>{esc(src.name)}</code></div>",
        "</header><div class='cards'>",
    ]
    for k, label in (("PASS", "达标"), ("FAIL", "未达标"), ("REC", "已记录"),
                     ("GATED", "闸门未开"), ("SKIP", "跳过"), ("ERROR", "执行异常")):
        if counts.get(k):
            parts.append(f"<div class='card'><div class='k'>{label}</div>"
                         f"<div class='v'>{esc(counts[k])}</div></div>")
    total = sum(v for v in counts.values() if isinstance(v, int))
    parts.append(f"<div class='card'><div class='k'>用例总数</div><div class='v'>{total or len(cases)}</div></div>")
    if agree_n is not None:
        parts.append(f"<div class='card'><div class='k'>与报告一致</div><div class='v'>{esc(agree_n)}</div></div>")
    if mismatch:
        parts.append(f"<div class='card'><div class='k'>与报告不一致</div><div class='v'>{len(mismatch)}</div></div>")
    parts.append("</div><div class='wrap'>")

    if mismatch:
        parts.append("<h2>与报告判定不一致的项</h2><table><thead><tr>"
                     "<th style='width:90px'>编号</th><th style='width:110px'>本次</th>"
                     "<th style='width:110px'>报告</th><th>说明</th></tr></thead><tbody>")
        by_id = {c.get("id"): c for c in cases}
        for m in mismatch:
            cid = m.get("id")
            c = by_id.get(cid) or {}
            parts.append(
                f"<tr><td class='id'>{esc(cid)}</td><td>{tag(norm_verdict(m.get('mine')))}</td>"
                f"<td>{tag(norm_verdict(m.get('report')))}</td>"
                f"<td>{render_asserts(c)}</td></tr>"
            )
        parts.append("</tbody></table>")

    parts.append("<h2>全部用例</h2><table><thead><tr>"
                 "<th style='width:82px'>编号</th><th style='width:64px'>分级</th>"
                 "<th style='width:86px'>本次</th><th>断言与观测</th></tr></thead><tbody>")
    for c in cases:
        cid = c.get("id")
        verdict = c.get("verdict") or ("GATED" if c.get("gated") else "REC")
        tier = c.get("tier") or c.get("kind") or ""
        lat = c.get("latency_s") or c.get("elapsed_s")
        note = c.get("note") or c.get("gated_reason") or ""
        cells = render_asserts(c)
        if note:
            cells += f'<div class="same">{esc(short(note, 160))}</div>'
        if lat:
            cells = f'<div class="same">{esc(lat)}s</div>' + cells
        parts.append(
            f"<tr><td class='id'>{esc(cid)}</td><td class='mono'>{esc(tier)}</td>"
            f"<td>{tag(verdict)}</td><td>{cells}</td></tr>"
        )
    parts.append("</tbody></table></div>")
    parts.append(f"<footer>由 ci/render_vendor119_html.py 生成 · 回执 {esc(src.as_posix())}</footer>")
    parts.append("</body></html>")

    out = Path(args.out) if args.out else src.with_suffix(".html")
    css = out.with_suffix(".css")

    if args.inline_css:
        # 独立单文件（邮件/离线传阅用）。注意：Jenkins 归档视图的 CSP 是
        # sandbox + style-src 'self'，内联 <style> 会被拦，页面退化成无样式纯文本，
        # 所以给 Jenkins 看的一律用外部 .css（默认分支）。
        head_css = f"<style>{CSS}</style>"
    else:
        css.write_text(CSS.strip() + "\n", encoding="utf-8")
        head_css = f'<link rel="stylesheet" href="{css.name}">'

    body = "\n".join(parts)
    body = body.replace(f"<style>{CSS}</style>", head_css)
    out.write_text(body, encoding="utf-8")
    print(f"HTML {out}  ({out.stat().st_size} B, {len(cases)} 项)")
    if not args.inline_css:
        print(f"CSS  {css}  ({css.stat().st_size} B)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
