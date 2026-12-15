"""把「模块 01 思考开关」+「模块 02 上下文缓存」两份回执渲染成一张页。

版式沿用 119 项验收的官方基线报告（`ci/render_vendor119_html.py` 的 CSS），
但明细改成折叠：每条用例只占一行，点「展开」在下方拉出抽屉，
模块 02 的写入侧（W 组）则收成「一列一协议、格内非流式/流式两行」的矩阵。

用法：
    python ci/render_modules_html.py \
        --m01 results/G14/m01/m01_thinking_result.json \
        --m02 results/G15/m02/m02_cache_result.json \
        --m02-spec ci/cases/m02_cache.json \
        -o results/modules_0102.html
"""
from __future__ import annotations

import argparse
import html
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from render_vendor119_html import CSS as BASE_CSS  # noqa: E402  与基线报告同一套皮
from m02_matrix import PROTOS, TOGGLE_JS, matrix_rows  # noqa: E402

VERDICT_ZH = {"PASS": "达标", "FAIL": "未达标", "REC": "已记录", "RECORD": "已记录",
              "GATED": "闸门未开", "SKIP": "跳过", "ERROR": "异常"}
CLS = {"PASS": "PASS", "FAIL": "FAIL", "REC": "REC", "RECORD": "REC",
       "GATED": "GATED", "SKIP": "SKIP", "ERROR": "ERROR"}
PROTO_ZH = {"chat": "Chat", "messages": "Messages", "responses": "Responses"}

EXTRA_CSS = """
.more{background:#1b2230;border:1px solid #2b3446;color:#7aa2f7;font-size:12.5px;
      padding:3px 10px;border-radius:6px;cursor:pointer;white-space:nowrap;font-family:inherit}
.more:hover{background:#222b3c}
tr.drawer>td{background:#0d1016;padding:12px 16px 14px}
.dgrid{display:grid;grid-template-columns:repeat(3,1fr);gap:16px}
.dcol{border-left:2px solid #262b36;padding-left:11px}
.dcolh{color:#9aa4b2;font-size:11.5px;letter-spacing:.04em;margin-bottom:6px}
.dcase{margin-bottom:11px}
.dcase .h{font-family:ui-monospace,Consolas,monospace;font-size:12px;color:#e6e8ee}
.dcase .why{color:#9aa4b2;font-size:12px;margin-top:3px}
.step{display:inline-block;background:#161a22;border:1px solid #262b36;border-radius:6px;
      padding:1px 7px;margin:3px 4px 0 0;font-size:11.5px;color:#9aa4b2;font-family:ui-monospace,Consolas,monospace}
.step b{color:#e6e8ee;font-weight:600}
.step .s{color:#2ea043}
.pill{display:inline-block;padding:0 7px;border-radius:999px;font-size:12px;font-weight:600;margin-right:6px}
.pill.ok{background:rgba(46,160,67,.16);color:#2ea043}
.pill.bad{background:rgba(209,73,91,.16);color:#d1495b}
.pill.warn{background:rgba(224,139,0,.16);color:#e08b00}
.pill.muted{background:rgba(107,114,128,.18);color:#6b7280}
.mrow{display:flex;align-items:center;gap:4px;margin:3px 0;white-space:nowrap}
.mrow .tag{color:#9aa4b2;font-size:11.5px;width:38px;flex:none;font-family:inherit}
.num{color:#9aa4b2;font-size:12px;font-family:ui-monospace,Consolas,monospace}
.num b{color:#e6e8ee;font-weight:600}
.num .cw{color:#e08b00}.num .cr{color:#3b82f6}
.num .c1h,.step .c1h{color:#a78bfa}
.na{color:#6b7280;font-size:12px}
td.pcell{width:196px}
tbody th{width:250px;font-weight:600;text-align:left}
tbody th .crit{display:block;color:#9aa4b2;font-size:12px;font-weight:400;margin-top:2px}
h3.sub2{margin:22px 0 8px;font-size:15px;color:#e6e8ee}
"""


def esc(v) -> str:
    return html.escape("" if v is None else str(v))


def tag(verdict: str) -> str:
    v = CLS.get(verdict or "REC", "REC")
    return f'<span class="tag t-{v}">{esc(VERDICT_ZH.get(v, v))}</span>'


def short(v, n=160) -> str:
    s = "" if v is None else str(v)
    s = s.replace("\n", " ")
    return s[:n] + ("…" if len(s) > n else "")


def m01_detail(case: dict) -> str:
    """模块 01：每个模式一行「非流式 达标 · 观测」，再补档位顺序。"""
    rows = []
    for mode, label in (("ns", "非流式"), ("s", "流式")):
        m = (case.get("modes") or {}).get(mode)
        if not m:
            continue
        v = m.get("verdict")
        detail = str(m.get("detail") or "")
        if detail.startswith(label):
            detail = detail[len(label):].lstrip(" ·")
        rows.append(f'<div class="dcase"><span class="pill {_pv(v)}">{esc(VERDICT_ZH.get(v, v))}</span>'
                    f'<b style="font-size:12px">{esc(label)}</b>'
                    f'<span class="why" style="display:inline"> · {esc(short(detail, 160))}</span></div>')
    tiers = case.get("tiers") if isinstance(case.get("tiers"), dict) else {}
    if tiers.get("order"):
        rows.append(f'<div class="why">档位观测顺序 <code>{esc(" → ".join(tiers["order"]))}</code>'
                    f'（按字符数，只记录）</div>')
    return "".join(rows) or '<span class="na">（无观测）</span>'


def m02_detail(case: dict) -> str:
    """模块 02：把每步压成「写→读」小片，再补一句判定依据。"""
    chips = []
    for o in case.get("obs") or []:
        if o.get("status") is None:
            continue
        if (o.get("n") or 1) > 1:
            chips.append(f'<span class="step"><b>{esc(o.get("label"))}</b> '
                         f'{o["n"]}路 写{o.get("writeN")}/读{o.get("readN")}</span>')
            continue
        bits = [f'<b>{esc(o.get("label"))}</b>', f'<span class="s">{esc(o.get("status"))}</span>']
        if o.get("writ") is not None:
            bits.append(f'写{o.get("writ")}')
        if o.get("cached") is not None:
            bits.append(f'读{o.get("cached")}')
        chips.append('<span class="step">' + " ".join(bits) + "</span>")
    detail = (case.get("detail") or "").split("｜")[0]
    return ("".join(chips) + f'<div class="why">{esc(short(detail, 170))}</div>')


def _pv(v: str) -> str:
    return {"PASS": "ok", "FAIL": "bad", "RECORD": "warn", "SKIP": "muted"}.get(v, "muted")


def fold_rows(cases: list[dict], fn) -> str:
    """一条用例一行，明细塞进紧跟其后的抽屉行。"""
    out = []
    for c in cases:
        out.append(
            f"<tr><td class='id'>{esc(c.get('id'))}</td>"
            f"<td class='mono'>{esc(PROTO_ZH.get(c.get('proto'), c.get('proto')))}</td>"
            f"<td class='mono'>{esc(c.get('level'))}</td>"
            f"<td>{tag(c.get('verdict'))}</td>"
            f"<td><button class='more' data-n='1'>展开 ▾</button></td></tr>"
            f"<tr class='drawer' hidden><td colspan='5'>{fn(c)}</td></tr>"
        )
    return "".join(out)


def load(path: str) -> dict:
    return json.loads(Path(path).read_text(encoding="utf-8"))


def main() -> int:
    ap = argparse.ArgumentParser(description="模块 01+02 → 一张折叠式报告")
    ap.add_argument("--m01", required=True, help="模块 01 回执 JSON")
    ap.add_argument("--m02", required=True, help="模块 02 回执 JSON")
    ap.add_argument("--m02-spec", default="ci/cases/m02_cache.json", help="模块 02 用例表（给写入侧矩阵取标题）")
    ap.add_argument("-o", "--out", required=True, help="输出 HTML")
    ap.add_argument("--title", default="", help="标题前缀，默认「渠道 x · 模型」")
    args = ap.parse_args()

    d1, d2 = load(args.m01), load(args.m02)
    c1 = d1.get("counts") or {}
    c2 = d2.get("counts") or {}
    cases1, cases2 = d1.get("cases") or [], d2.get("cases") or []
    import re as _re
    hit = _re.search(r"(\d{2,4})", Path(args.m01).name)
    channel = hit.group(1) if hit else "166"
    model = d1.get("model") or d2.get("model") or "?"
    base = d1.get("base") or d2.get("base") or ""
    title = args.title or f"渠道 {channel} · {model}"

    spec2 = load(args.m02_spec) if Path(args.m02_spec).exists() else {"cases": []}
    w_ids = {c["id"]: c for c in spec2.get("cases") or [] if str(c.get("id", "")).startswith("M02-W-")}
    recs2 = {c["id"]: c for c in cases2}
    behavior = [c for c in cases2 if not str(c.get("id", "")).startswith("M02-W-")]
    w_rows, w_stat = matrix_rows(w_ids, recs2)

    total_req = (d1.get("requests") or 0) + (d2.get("requests") or 0)
    total = len(cases1) + len(cases2)
    passed = int(c1.get("PASS", 0)) + int(c2.get("PASS", 0))
    failed = int(c1.get("FAIL", 0)) + int(c2.get("FAIL", 0))
    rec_n = total - passed - failed
    rate = (passed / total * 100) if total else 0

    parts = [
        "<!doctype html><html lang='zh-CN'><head><meta charset='utf-8'>",
        f"<title>{esc(title)} · 模块 01+02 接入验收</title>"
        f"<style>{BASE_CSS}{EXTRA_CSS}</style></head><body>",
        "<header>",
        f"<h1>{esc(title)} · 模块 01+02 接入验收</h1>",
        f"<div class='sub'>思考开关 + 上下文缓存 · 目标 <code>{esc(base)}</code>"
        f"{' ｜ <b style=\"color:#e08b00\">模块 02 为模拟网关回执，非真实渠道</b>' if '127.0.0.1' in str(d2.get('base')) else ''}"
        f" · 生成自 <code>{esc(Path(args.m01).name)}</code> + <code>{esc(Path(args.m02).name)}</code></div>",
        "</header><div class='cards'>",
        f"<div class='card'><div class='k'>用例总数</div><div class='v'>{total}</div></div>",
        f"<div class='card'><div class='k'>达标</div><div class='v'>{passed}</div></div>",
        f"<div class='card'><div class='k'>未达标</div><div class='v'>{failed}</div></div>",
        f"<div class='card'><div class='k'>已记录</div><div class='v'>{rec_n}</div></div>",
        f"<div class='card'><div class='k'>达标率</div><div class='v'>{rate:.1f}%</div></div>",
        f"<div class='card'><div class='k'>请求</div><div class='v'>{total_req}</div></div>",
        "</div><div class='wrap'>",
    ]

    parts.append("<h2>一、模块 01 · 思考开关</h2>")
    parts.append(f"<div class='sub' style='margin:-4px 0 10px'>{len(cases1)} 例 · "
                 f"{d1.get('requests')} 请求 · 用时 {d1.get('elapsed_sec')}s · 点行末「展开」看断言与观测</div>")
    parts.append("<table><thead><tr><th style='width:110px'>编号</th>"
                 "<th style='width:96px'>协议</th><th style='width:64px'>分级</th>"
                 "<th style='width:96px'>本次</th><th style='width:120px'>明细</th></tr></thead><tbody>")
    parts.append(fold_rows(cases1, m01_detail))
    parts.append("</tbody></table>")

    parts.append("<h2>二、模块 02 · 上下文缓存</h2>")
    parts.append(f"<div class='sub' style='margin:-4px 0 10px'>{len(cases2)} 例 · "
                 f"{d2.get('requests')} 请求 · 用时 {d2.get('elapsed_sec')}s</div>")
    parts.append("<h3 class='sub2'>2.1 缓存行为（300 token 输入 · 块大小/变体/多轮/工具/参数容错）</h3>")
    parts.append("<table><thead><tr><th style='width:110px'>编号</th>"
                 "<th style='width:96px'>协议</th><th style='width:64px'>分级</th>"
                 "<th style='width:96px'>本次</th><th style='width:120px'>明细</th></tr></thead><tbody>")
    parts.append(fold_rows(behavior, m02_detail))
    parts.append("</tbody></table>")

    parts.append("<h3 class='sub2'>2.2 写入侧（7 类基准 × 3 协议 × 流式/非流式）</h3>")
    parts.append("<div class='sub' style='margin:-4px 0 8px'>一列一协议，格内上行非流式、下行流式；"
                 "点行末「展开」看每一步的写入/命中与判定依据</div>")
    parts.append("<table><thead><tr><th>基准</th><th>Chat</th><th>Messages</th><th>Responses</th>"
                 "<th style='width:130px'>明细</th></tr></thead><tbody>")
    parts.append(w_rows)
    parts.append("</tbody></table>")
    parts.append(f"<div class='sub' style='margin-top:10px'>写入侧已判 {w_stat['judged']} 条："
                 f"达标 {w_stat['PASS']} · 未达标 {w_stat['FAIL']} · 已记录 {w_stat['RECORD']}。"
                 f"读 <code>cached</code> 管读、<code>writ</code> 管写；分桶看 "
                 f"<code>cache_creation.ephemeral_5m_input_tokens</code> / <code>..._1h_...</code>。</div>")

    parts.append(f"<footer>由 ci/render_modules_html.py 生成 · "
                 f"{esc(Path(args.m01).as_posix())} / {esc(Path(args.m02).as_posix())}</footer>")
    parts.append(f"<script>{{const PROTO=[{','.join(repr(p[1]) for p in PROTOS)}];}}{TOGGLE_JS}</script>")
    parts.append("</body></html>")

    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text("\n".join(parts), encoding="utf-8")
    print(f"HTML {out}  ({out.stat().st_size} B, 用例 {len(cases1)}+{len(cases2)}, 写入侧已判 {w_stat['judged']})")
    return 0


if __name__ == "__main__":
    sys.exit(main())
