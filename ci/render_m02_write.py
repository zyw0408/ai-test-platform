"""模块 02 写入侧（W 组）渲染：一条基准一行、三协议一列，流式/非流式收到同一格里，
具体每一步折叠在行末「明细」里。

用法：
    python ci/render_m02_write.py --spec ci/cases/m02_cache.json --out reports/2026-12/m02_cache_write_plan.html
    python ci/render_m02_write.py --spec ci/cases/m02_cache.json --result temp/_m02_mock.json \
        --out reports/2026-12/m02_cache_write.html
"""
from __future__ import annotations

import argparse
import html
import json
from collections import OrderedDict
from pathlib import Path

BASES = OrderedDict([
    ("W-01", ("主干：冷写 → 热读 → 复读", "命中轮不得再写入（不重复计费）")),
    ("W-02", ("1h 档位自证", "1h 桶写入量必须 >0，只写 5m 桶即静默降级")),
    ("W-03", ("档位切换 5m→1h", "切档后只该命中既有块，不该重写")),
    ("W-04", ("严格拒绝", "ttl=1H / mode=123 / ttl=300 / mode=readonly → 400 且点名字段")),
    ("W-05", ("宽容降级", "ttl=\"\" / 30m / mode=null / ttl=null → 200 且照常写入")),
    ("W-06", ("多轮增量", "第二轮只写新增部分，writ < 输入 token")),
    ("W-07", ("messages 静默接受", "cache_control 非法值官方吞掉仍 200")),
    ("W-08", ("8 路并发抢写", "同时冷写只该落 1 份，命中轮不再写")),
])

PROTOS = [("C", "Chat"), ("M", "Messages"), ("R", "Responses")]
VERDICT_CN = {"PASS": "通过", "FAIL": "失败", "RECORD": "记录", "ERROR": "异常", "SKIP": "未跑"}
VC = {"PASS": "ok", "FAIL": "bad", "RECORD": "warn", "ERROR": "bad", "SKIP": "muted"}

CSS = """
:root{--bg:#0f1115;--panel:#171a21;--line:#262b36;--fg:#e6e8ee;--dim:#9aa4b2;
      --ok:#2ea043;--bad:#d1495b;--warn:#e08b00;--muted:#6b7280;--cw:#e08b00;--cr:#3b82f6;}
*{box-sizing:border-box}
body{margin:0;background:var(--bg);color:var(--fg);font:14px/1.6 -apple-system,"Segoe UI","Microsoft YaHei",sans-serif}
header{padding:26px 32px 12px;border-bottom:1px solid var(--line)}
h1{margin:0 0 6px;font-size:21px;font-weight:650}
.sub{color:var(--dim);font-size:13px}
.cards{display:flex;gap:12px;flex-wrap:wrap;padding:16px 32px}
.card{background:var(--panel);border:1px solid var(--line);border-radius:10px;padding:10px 16px;min-width:104px}
.card .k{color:var(--dim);font-size:12px}
.card .v{font-size:19px;font-weight:650;margin-top:2px}
.wrap{padding:0 32px 46px}
table{width:100%;border-collapse:collapse;background:var(--panel);border:1px solid var(--line);border-radius:10px;overflow:hidden}
th,td{padding:9px 11px;border-bottom:1px solid var(--line);vertical-align:top;text-align:left}
thead th{background:#1d222b;color:var(--dim);font-size:12px;font-weight:600}
tbody th{width:250px;font-weight:600}
tbody th .crit{display:block;color:var(--dim);font-size:12px;font-weight:400;margin-top:2px}
td.pcell{width:196px}
.pill{display:inline-block;padding:0 7px;border-radius:999px;font-size:12px;font-weight:600;margin-right:6px}
.pill.ok{background:rgba(46,160,67,.16);color:var(--ok)}
.pill.bad{background:rgba(209,73,91,.16);color:var(--bad)}
.pill.warn{background:rgba(224,139,0,.16);color:var(--warn)}
.pill.muted{background:rgba(107,114,128,.18);color:var(--muted)}
.mrow{display:flex;align-items:center;gap:4px;margin:3px 0;white-space:nowrap}
.mrow .tag{color:var(--dim);font-size:11.5px;width:38px;flex:none}
.num{color:var(--dim);font-size:12px;font-family:ui-monospace,Consolas,monospace}
.num b{color:var(--fg);font-weight:600}
.num .cw{color:var(--cw)}
.num .cr{color:var(--cr)}
.num .c1h{color:#a78bfa}
.na{color:var(--muted);font-size:12px}
details{display:inline-block;width:100%}
.more{background:#1b2230;border:1px solid #2b3446;color:#7aa2f7;font-size:12.5px;
      padding:3px 10px;border-radius:6px;cursor:pointer;white-space:nowrap}
.more:hover{background:#222b3c}
tr.drawer>td{background:#11141a;padding:12px 14px 14px}
.dgrid{display:grid;grid-template-columns:repeat(3,1fr);gap:14px}
.dcol{border-left:2px solid var(--line);padding-left:10px}
.dcolh{color:var(--dim);font-size:11.5px;letter-spacing:.04em;margin-bottom:6px}
.dl{margin-top:8px}
.dcase{margin-bottom:11px}
.dcase .h{font-family:ui-monospace,Consolas,monospace;font-size:12px;color:var(--fg)}
.step{display:inline-block;background:#161a22;border:1px solid var(--line);border-radius:6px;padding:1px 7px;margin:3px 4px 0 0;font-size:11.5px;color:var(--dim)}
.step b{color:var(--fg);font-weight:600}
.step .s{color:var(--ok)}
.why{color:var(--dim);font-size:12px;margin-top:3px}
code{font-family:ui-monospace,Consolas,monospace;font-size:12px;color:#c9d1d9;background:#11141a;padding:1px 5px;border-radius:4px}
footer{color:var(--dim);font-size:12px;padding:0 32px 30px}
"""


def esc(v) -> str:
    return html.escape("" if v is None else str(v))


def load(p: str) -> dict:
    return json.loads(Path(p).read_text(encoding="utf-8"))


def brief(obs: list[dict]) -> str:
    """把一条用例压成「写X →读Y/写Z」；并发步压成「8路 写1/读7」。"""
    if not obs:
        return ""
    first, last = obs[0], obs[-1]
    if first.get("status") not in (200, None):
        return f"首{esc(first.get('status'))}"
    bits = []
    if (first.get("n") or 1) > 1:
        bits.append(f"{first['n']}路 <span class='cw'>写{esc(first.get('writeN'))}</span>"
                    f"/<span class='cr'>读{esc(first.get('readN'))}</span>")
        if len(obs) > 1:
            bits.append(f"→<span class='cw'>写{esc(last.get('writeN'))}</span>"
                        f"/<span class='cr'>读{esc(last.get('readN'))}</span>")
    else:
        if first.get("writ") is not None:
            bits.append(f"写<b class='cw'>{esc(first['writ'])}</b>")
        if len(obs) > 1 and last.get("cached") is not None:
            bits.append(f"→读<b class='cr'>{esc(last['cached'])}</b>/写<b class='cw'>{esc(last.get('writ'))}</b>")
        elif last.get("cached") is not None:
            bits.append(f"读<b class='cr'>{esc(last['cached'])}</b>")
    one1h = next((o["w1h"] for o in obs if o.get("w1h")), 0)
    if one1h:
        bits.append(f"1h<b class='c1h'>{esc(one1h)}</b>")
    return " ".join(bits)


def steps_of(obs: list[dict]) -> str:
    out = []
    for o in obs:
        if o.get("status") is None:
            continue
        parts = [f"<b>{esc(o.get('label'))}</b>", f"<span class='s'>{esc(o.get('status'))}</span>"]
        if (o.get("n") or 1) > 1:
            parts.append(f"{o['n']}路 写<b class='cw'>{esc(o.get('writeN'))}</b>"
                         f"/读<b class='cr'>{esc(o.get('readN'))}</b>")
            out.append("<span class='step'>" + " ".join(parts) + "</span>")
            continue
        if o.get("writ") is not None:
            parts.append(f"写<b class='cw'>{esc(o.get('writ'))}</b>")
        if o.get("cached") is not None:
            parts.append(f"读<b class='cr'>{esc(o.get('cached'))}</b>")
        if o.get("w5m"):
            parts.append(f"5m<b>{esc(o.get('w5m'))}</b>")
        if o.get("w1h"):
            parts.append(f"1h<b class='c1h'>{esc(o.get('w1h'))}</b>")
        out.append("<span class='step'>" + " ".join(parts) + "</span>")
    return "".join(out)


def line(rec: dict | None, mode: str) -> str:
    tag = f"<span class='tag'>{mode}</span>"
    if not rec:
        return f"<div class='mrow'>{tag}<span class='na'>—</span></div>"
    v = rec.get("verdict", "SKIP")
    return (f"<div class='mrow'>{tag}<span class='pill {VC.get(v, 'muted')}'>{VERDICT_CN.get(v, v)}</span>"
            f"<span class='num'>{brief(rec.get('obs') or [])}</span></div>")


def detail_block(recs: list[dict]) -> str:
    if not recs:
        return "<span class='na'>本行无适用用例</span>"
    cols = []
    for i, (_key, label) in enumerate(PROTOS):
        group = recs[i * 2:i * 2 + 2]
        if not group:
            cols.append(f"<div class='dcol'><div class='dcolh'>{label}</div><span class='na'>不适用</span></div>")
            continue
        body = []
        for rec in group:
            v = rec.get("verdict", "SKIP")
            why = (rec.get("detail") or "").split("｜")[0]
            body.append(
                f"<div class='dcase'><div class='h'>{esc(rec.get('id'))} "
                f"<span class='pill {VC.get(v, 'muted')}'>{VERDICT_CN.get(v, v)}</span></div>"
                f"{steps_of(rec.get('obs') or [])}"
                f"<div class='why'>{esc(why)}</div></div>"
            )
        cols.append(f"<div class='dcol'><div class='dcolh'>{label}</div>{''.join(body)}</div>")
    return f"<div class='dgrid'>{''.join(cols)}</div>"


def main() -> int:
    ap = argparse.ArgumentParser(description="模块 02 写入侧矩阵（三协议合并 + 折叠明细）")
    ap.add_argument("--spec", required=True)
    ap.add_argument("--result", help="回执 JSON；不给就是计划视图")
    ap.add_argument("--out", required=True)
    ap.add_argument("--title", default="模块 02 写入侧 · 缓存写入矩阵")
    args = ap.parse_args()

    spec = load(args.spec)
    by_id = {c["id"]: c for c in spec.get("cases") or []}
    recs = {c["id"]: c for c in (load(args.result).get("cases") or [])} if args.result else {}
    meta = load(args.result) if args.result else {}

    rows, n_all, n_pass, n_fail, n_rec = [], 0, 0, 0, 0
    for base, (title, crit) in BASES.items():
        cells, detail = [], []
        for key, _label in PROTOS:
            pair = []
            inner = []
            for mode, suffix in (("非流式", "N"), ("流式", "S")):
                cid = f"M02-{base}-{key}{suffix}"
                rec = recs.get(cid)
                pair.append(line(rec, mode))
                if rec:
                    inner.append(rec)
                    n_all += 1
                    v = rec.get("verdict")
                    n_pass += v == "PASS"
                    n_fail += v == "FAIL"
                    n_rec += v in ("RECORD", "SKIP")
                elif cid in by_id:
                    n_all += 1
            cells.append("<td class='pcell'>" + "".join(pair) + "</td>")
            detail.extend(inner)
        rows.append(
            f"<tr><th>{esc(title)}<span class='crit'>{esc(crit)}</span></th>"
            + "".join(cells)
            + f"<td><button class='more' data-n='{len(detail)}'>展开 {len(detail)} 条 ▾</button></td></tr>"
            + f"<tr class='drawer' hidden><td colspan='5'>{detail_block(detail)}</td></tr>"
        )

    count = len([c for c in by_id if c.startswith("M02-W-")])
    cards = [
        ("写入侧用例", count),
        ("已判", n_all if args.result else 0),
        ("通过", n_pass),
        ("记录", n_rec),
        ("失败", n_fail),
        ("请求", meta.get("requests") or "—"),
    ]
    head = "".join(f"<div class='card'><div class='k'>{k}</div><div class='v'>{esc(v)}</div></div>"
                   for k, v in cards)
    mode = ("实测回执 " + esc(Path(args.result).name)) if args.result else "计划视图（尚未执行）"
    body = f"""<!doctype html><html lang='zh-CN'><head><meta charset='utf-8'>
<title>{esc(args.title)}</title><style>{CSS}</style></head><body>
<header><h1>{esc(args.title)}</h1>
<div class='sub'>{mode} · 一列一协议，同格的「非流式 / 流式」两行并排；每一步的写入/命中折叠在行末</div></header>
<div class='cards'>{head}</div>
<div class='wrap'>
<table><thead><tr><th>基准（7 类 + 并发）</th><th>Chat</th><th>Messages</th><th>Responses</th><th style='width:230px'>明细</th></tr></thead>
<tbody>{''.join(rows)}</tbody></table>
<div class='sub' style='margin-top:12px'>读 <code>cached</code> 管读、<code>writ</code> 管写；
写入量取 <code>cache_write_tokens</code> / <code>cache_creation_input_tokens</code>，分桶取
<code>cache_creation.ephemeral_5m_input_tokens</code> / <code>..._1h_...</code>。</div>
</div>
<footer>由 ci/render_m02_write.py 生成 · 用例表 {esc(Path(args.spec).name)}</footer>
<script>
document.querySelectorAll('button.more').forEach(function (b) {{
  b.addEventListener('click', function () {{
    var tr = b.closest('tr'), d = tr.nextElementSibling;
    d.hidden = !d.hidden;
    b.textContent = d.hidden ? ('展开 ' + b.dataset.n + ' 条 ▾') : '收起 ▴';
  }});
}});
</script>
</body></html>"""
    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(body, encoding="utf-8")
    print(f"{out}  {out.stat().st_size} 字节  写入侧用例 {count}（已判 {n_all}）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
