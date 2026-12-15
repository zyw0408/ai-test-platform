"""模块 02 写入侧（W 组）矩阵片段：一条基准一行、一列一个协议、
格内「非流式 / 流式」两行，明细走抽屉行（colspan 跨表）。

两个页面共用：ci/render_m02_write.py（单页矩阵）与 ci/render_modules_html.py（合并报告）。
只吐 HTML 片段 + 统计数据，CSS 与外壳由调用方给。
"""
from __future__ import annotations

import html
from collections import OrderedDict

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

TOGGLE_JS = """
document.querySelectorAll('button.more').forEach(function (b) {
  b.addEventListener('click', function () {
    var tr = b.closest('tr'), d = tr.nextElementSibling;
    d.hidden = !d.hidden;
    b.textContent = d.hidden ? ('展开 ' + b.dataset.n + ' 条 \u25be') : '收起 \u25b4';
  });
});"""


def esc(v) -> str:
    return html.escape("" if v is None else str(v))


def brief(obs: list[dict]) -> str:
    """一条用例压成「写X →读Y/写Z」；并发行压成「8路 写1/读7」。"""
    if not obs:
        return ""
    first, last = obs[0], obs[-1]
    if first.get("status") not in (200, None):
        return f"首{esc(first.get('status'))}"
    bits: list[str] = []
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
        else:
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


def cell_line(rec: dict | None, mode: str) -> str:
    tag = f"<span class='tag'>{mode}</span>"
    if not rec:
        return f"<div class='mrow'>{tag}<span class='na'>—</span></div>"
    v = rec.get("verdict", "SKIP")
    return (f"<div class='mrow'>{tag}<span class='pill {VC.get(v, 'muted')}'>{VERDICT_CN.get(v, v)}</span>"
            f"<span class='num'>{brief(rec.get('obs') or [])}</span></div>")


def _case_block(rec: dict) -> str:
    v = rec.get("verdict", "SKIP")
    why = (rec.get("detail") or "").split("｜")[0]
    return (
        f"<div class='dcase'><div class='h'>{esc(rec.get('id'))} "
        f"<span class='pill {VC.get(v, 'muted')}'>{VERDICT_CN.get(v, v)}</span></div>"
        f"{steps_of(rec.get('obs') or [])}"
        f"<div class='why'>{esc(why)}</div></div>"
    )


def detail_grid(grouped: dict[str, list[dict]]) -> str:
    """grouped: {协议字母: [rec, ...]} → 三列明细。"""
    cols = []
    for key, label in PROTOS:
        group = grouped.get(key) or []
        if not group:
            cols.append(f"<div class='dcol'><div class='dcolh'>{label}</div>"
                        f"<span class='na'>不适用</span></div>")
            continue
        cols.append(f"<div class='dcol'><div class='dcolh'>{label}</div>"
                    f"{''.join(_case_block(r) for r in group)}</div>")
    return f"<div class='dgrid'>{''.join(cols)}</div>"


def matrix_rows(by_id: dict[str, dict], recs: dict[str, dict]) -> tuple[str, dict]:
    """返回（tbody 内 HTML, 统计）。by_id 是 spec 里 W 组用例，recs 是回执行。"""
    rows: list[str] = []
    stat = {"total": 0, "judged": 0, "PASS": 0, "FAIL": 0, "RECORD": 0}
    for base, (title, crit) in BASES.items():
        cells, grouped = [], {}
        for key, _label in PROTOS:
            pair, inner = [], []
            for mode, suffix in (("非流式", "N"), ("流式", "S")):
                cid = f"M02-{base}-{key}{suffix}"
                rec = recs.get(cid)
                pair.append(cell_line(rec, mode))
                if rec:
                    inner.append(rec)
                    stat["judged"] += 1
                    v = rec.get("verdict")
                    if v in stat:
                        stat[v] += 1
                elif cid in by_id:
                    stat["judged"] += 0
            grouped[key] = inner
            cells.append("<td class='pcell'>" + "".join(pair) + "</td>")
        n = sum(len(v) for v in grouped.values())
        rows.append(
            f"<tr><th>{esc(title)}<span class='crit'>{esc(crit)}</span></th>"
            + "".join(cells)
            + f"<td><button class='more' data-n='{n}'>展开 {n} 条 ▾</button></td></tr>"
            + f"<tr class='drawer' hidden><td colspan='5'>{detail_grid(grouped)}</td></tr>"
        )
    stat["total"] = len(by_id)
    return "".join(rows), stat
