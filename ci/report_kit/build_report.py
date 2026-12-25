"""品度云测试报告生成器

把一份 JSON 数据渲染成单文件 HTML：
    顶栏（被测模型 + 时间点） → 标题「品度云测试」 → 测试项统计
    → 左侧可滚动分栏（按大项分组、子项 A01/A02/B01…，点击跳转、滚动高亮）
    → 右侧正文（每个测试项：断言 / 请求体 / 响应体 / 关键响应头 / 矩阵表 / 步骤）

用法：
    python build_report.py --data report.json -o report.html [--title 品度云测试] [--theme light|dark]

数据契约见同目录 SKILL.md 的「JSON 契约」一节。
"""
from __future__ import annotations

import argparse
import html
import json
from pathlib import Path

VERDICT = {
    "PASS": ("通过", "ok"), "FAIL": ("未通过", "bad"), "RECORD": ("记录", "warn"),
    "REC": ("记录", "warn"), "SKIP": ("跳过", "muted"), "ERROR": ("异常", "bad"),
    "GATED": ("闸门未开", "muted"),
}

CSS_LIGHT = """
:root{--bg:#f6f7f9;--card:#fff;--ink:#151a21;--dim:#5f6b7a;--line:#e3e7ed;
      --acc:#1f6feb;--ok:#1a7f37;--bad:#c0392b;--warn:#b25e00;--muted:#8b95a3;
      --code:#0f141b;--codetx:#e6e8ee;}
*{box-sizing:border-box}
html{scroll-behavior:smooth}
body{margin:0;background:var(--bg);color:var(--ink);
     font:14px/1.65 -apple-system,"Segoe UI","Microsoft YaHei",system-ui,sans-serif}
/* 顶栏 */
.topbar{position:sticky;top:0;z-index:50;display:flex;align-items:center;justify-content:space-between;
        gap:16px;padding:10px 28px;background:#0d1524;color:#e8eef8;border-bottom:1px solid #1d2a3d}
.topbar .left{display:flex;align-items:center;gap:12px;flex-wrap:wrap}
.brand{font-weight:700;letter-spacing:.06em;font-size:13px;color:#7fb3ff;
       border:1px solid #2a4a78;border-radius:5px;padding:1px 8px}
.model{font-size:14px;font-weight:650}
.topbar .ts{font-size:12.5px;color:#9fb0c7;font-family:ui-monospace,Consolas,monospace}
/* 标题 */
.hero{padding:26px 28px 6px}
.hero h1{margin:0;font-size:27px;letter-spacing:.04em}
.hero .sub{margin-top:7px;color:var(--dim);font-size:13px}
.hero .sub code{background:#eceff4;padding:1px 6px;border-radius:4px;font-size:12.5px}
/* 统计 */
.stats{display:flex;gap:10px;flex-wrap:wrap;padding:14px 28px 18px}
.stat{background:var(--card);border:1px solid var(--line);border-radius:10px;padding:9px 15px;min-width:96px}
.stat .k{color:var(--dim);font-size:11.5px;letter-spacing:.03em}
.stat .v{font-size:20px;font-weight:700;margin-top:1px}
.stat.ok .v{color:var(--ok)}.stat.bad .v{color:var(--bad)}.stat.warn .v{color:var(--warn)}
/* 两栏 */
.layout{display:grid;grid-template-columns:264px minmax(0,1fr);gap:0;
        align-items:start;border-top:1px solid var(--line)}
.nav{position:sticky;top:47px;max-height:calc(100vh - 47px);overflow-y:auto;
     padding:16px 10px 40px 18px;border-right:1px solid var(--line);background:#fbfcfd}
.nav-g{margin-bottom:16px}
.nav-g .gt{display:flex;align-items:baseline;justify-content:space-between;gap:8px;
           font-size:12px;color:var(--dim);letter-spacing:.05em;padding:0 6px 5px;
           border-bottom:1px dashed var(--line);margin-bottom:5px}
.nav-g .gt b{color:var(--ink);font-size:12.5px;letter-spacing:0}
.nav a{display:block;padding:4px 8px;border-radius:6px;color:#33414f;text-decoration:none;
       font-size:12.5px;white-space:nowrap;overflow:hidden;text-overflow:ellipsis;
       border-left:2px solid transparent}
.nav a:hover{background:#eef3fb}
.nav a.on{background:#e7f0ff;color:#0b4fbf;border-left-color:var(--acc);font-weight:600}
.nav a .dot{display:inline-block;width:6px;height:6px;border-radius:50%;margin-right:6px;vertical-align:1px}
.dot.ok{background:var(--ok)}.dot.bad{background:var(--bad)}
.dot.warn{background:var(--warn)}.dot.muted{background:var(--muted)}
/* 正文 */
.content{padding:18px 28px 60px;min-width:0}
.grp-h{margin:26px 0 10px;font-size:16px;font-weight:700;letter-spacing:.02em}
.grp-h:first-child{margin-top:6px}
.grp-h .n{color:var(--dim);font-weight:400;font-size:13px;margin-left:8px}
.item{background:var(--card);border:1px solid var(--line);border-radius:12px;
      margin-bottom:14px;scroll-margin-top:60px;overflow:hidden}
.item-h{display:flex;align-items:center;gap:10px;flex-wrap:wrap;padding:11px 16px;
        border-bottom:1px solid var(--line);background:#fcfdfe}
.item-h .id{font-family:ui-monospace,Consolas,monospace;font-size:12.5px;color:#0b4fbf;
            background:#eaf2ff;border-radius:5px;padding:1px 7px;font-weight:600}
.item-h .t{font-weight:650;font-size:13.5px}
.item-h .sp{flex:1}
.item-h .meta{color:var(--dim);font-size:12px;font-family:ui-monospace,Consolas,monospace}
.badge{font-size:12px;font-weight:700;border-radius:999px;padding:1px 9px}
.badge.ok{background:#e7f6ec;color:var(--ok)}
.badge.bad{background:#fdecea;color:var(--bad)}
.badge.warn{background:#fdf2e2;color:var(--warn)}
.badge.muted{background:#eef1f5;color:var(--muted)}
.item-b{padding:13px 16px 15px}
.blk{margin-bottom:13px}
.blk:last-child{margin-bottom:0}
.blk-h{font-size:12px;color:var(--dim);letter-spacing:.06em;margin-bottom:5px;font-weight:600}
pre{margin:0;background:var(--code);color:var(--codetx);border-radius:8px;padding:10px 12px;
    font-family:ui-monospace,Consolas,monospace;font-size:12px;line-height:1.55;
    max-height:260px;overflow:auto;white-space:pre-wrap;word-break:break-word}
.kv{width:100%;border-collapse:collapse;font-size:12.5px}
.kv td{border-bottom:1px solid var(--line);padding:4px 8px;vertical-align:top}
.kv td.k{width:230px;color:var(--dim);font-family:ui-monospace,Consolas,monospace}
.mx{width:100%;border-collapse:collapse;font-size:12.5px;background:#fff}
.mx-wrap{overflow-x:auto}
.mx th,.mx td{border:1px solid var(--line);padding:8px 12px;text-align:left;vertical-align:top;white-space:nowrap}
.mx td.t-ok,.mx td.t-warn,.mx td.t-bad,.mx td.cell .sub{white-space:normal}
.mx td.cell:last-child{min-width:190px}
.mx thead th{background:#f2f5f9;color:var(--dim);font-size:12px;font-weight:600}
.mx.wide{font-size:11.5px}
.mx.wide th,.mx.wide td{padding:5px 7px}
.mx.wide thead th{font-size:11px}
.mx td.cell{white-space:pre-wrap}
.mx .sub{display:block;color:var(--dim);font-size:11.5px;font-weight:400;margin-top:2px}
.mx tr.rowlabel td{background:#fafbfd;font-weight:650}
details.pk{border:1px solid var(--line);border-radius:8px;margin:8px 0;background:#fff}
details.pk>summary{cursor:pointer;padding:8px 12px;font-weight:600;font-size:13px;color:#2b3440}
details.pk[open]>summary{border-bottom:1px solid var(--line);background:#f8fafc}
.pk-b{padding:6px 12px 10px}
.pk-h{font-size:11.5px;color:var(--dim);margin:6px 0 4px;letter-spacing:.03em}
details.pk pre{margin:0;max-height:none}
.t-ok{color:var(--ok);font-weight:600}.t-bad{color:var(--bad);font-weight:600}
.t-warn{color:var(--warn);font-weight:600}.t-muted{color:var(--muted)}
.chips{display:flex;gap:6px;flex-wrap:wrap}
.chip{border:1px solid var(--line);border-radius:6px;padding:1px 8px;font-size:11.5px;
      color:#46536a;font-family:ui-monospace,Consolas,monospace;background:#fbfcfd}
.chip b{color:var(--ink)}
.chip .s{color:var(--ok)}
.asserts{list-style:none;margin:0;padding:0}
.asserts li{display:flex;gap:8px;padding:3px 0;font-size:12.5px}
.asserts .ok{color:var(--ok)}.asserts .no{color:var(--bad)}.asserts .na{color:var(--warn)}
.asserts .nm{font-family:ui-monospace,Consolas,monospace;color:#33414f}
.foot{color:var(--dim);font-size:12px;padding:0 28px 34px;border-top:1px solid var(--line);padding-top:14px}
@media (max-width:900px){.layout{grid-template-columns:1fr}
  .nav{position:static;max-height:none;border-right:0;border-bottom:1px solid var(--line)}}
"""


def esc(v) -> str:
    return html.escape("" if v is None else str(v))


def pretty(obj) -> str:
    if isinstance(obj, str):
        return obj
    try:
        return json.dumps(obj, ensure_ascii=False, indent=2)
    except (TypeError, ValueError):
        return str(obj)


def cell_html(cell) -> str:
    if cell is None:
        return "<td class='cell t-muted'>—</td>"
    if isinstance(cell, dict):
        tone = cell.get("tone", "")
        main = esc(cell.get("t", ""))
        sub = cell.get("sub")
        extra = f"<span class='sub'>{esc(sub)}</span>" if sub else ""
        cls = f"t-{tone}" if tone else ""
        return f"<td class='cell {cls}'>{main}{extra}</td>"
    return f"<td class='cell'>{esc(cell)}</td>"


def matrix_html(mx: dict) -> str:
    head = mx.get("head") or []
    rows = mx.get("rows") or []
    parts = [f"<div class='mx-wrap'><table class='mx{' wide' if len(head) >= 12 else ''}'><thead><tr>"]
    for h in head:
        parts.append(f"<th>{esc(h)}</th>")
    # 有 label 列时表头多一格；宽表（列全是数据）不加
    cells0 = len(rows[0].get("cells") or []) if rows else 0
    has_label = bool(rows) and head and len(head) == cells0 + 1
    if has_label:
        parts.append("<th class='rowlabel'></th>")
    parts.append("</tr></thead><tbody>")
    for r in rows:
        hint = r.get("hint")
        label = esc(r.get("label", ""))
        if hint:
            label += f"<span class='sub'>{esc(hint)}</span>"
        lead = f"<td class='rowlabel'>{label}</td>" if has_label else ""
        parts.append(f"<tr>{lead}"
                     + "".join(cell_html(c) for c in (r.get("cells") or [])) + "</tr>")
    parts.append("</tbody></table></div>")
    if mx.get("note"):
        parts.append(f"<div class='sub' style='color:#5f6b7a;font-size:12px;margin-top:6px'>{esc(mx['note'])}</div>")
    return "".join(parts)


def item_html(it: dict) -> str:
    v = it.get("verdict", "RECORD")
    vtxt, vtone = VERDICT.get(v, (v, "muted"))
    parts = [f"<article class='item' id='i-{esc(it.get('id'))}' data-item='{esc(it.get('id'))}'>"]
    src = it.get("source")
    src_tag = ""
    if src == "mock":
        src_tag = "<span class='src src-mock'>模拟网关</span>"
    elif src == "real":
        src_tag = "<span class='src src-real'>真渠道</span>"
    parts.append("<div class='item-h'>"
                 f"<span class='id'>{esc(it.get('id'))}</span>"
                 f"<span class='t'>{esc(it.get('title', ''))}</span>"
                 f"{src_tag}"
                 "<span class='sp'></span>")
    meta = it.get("meta") or {}
    bits = []
    if it.get("level"):
        bits.append(esc(it["level"]))
    for k in ("requests", "elapsed_ms"):
        if meta.get(k):
            bits.append(f"{esc(k)} {esc(meta[k])}")
    if bits:
        parts.append(f"<span class='meta'>{' · '.join(bits)}</span>")
    parts.append(f"<span class='badge {vtone}'>{esc(vtxt)}</span></div><div class='item-b'>")

    asserts = it.get("asserts") or []
    if asserts:
        parts.append("<div class='blk'><div class='blk-h'>断言判断</div><ul class='asserts'>")
        for a in asserts:
            ok = a.get("ok")
            mark = "✓" if ok is True else ("✗" if ok is False else "•")
            cls = "ok" if ok is True else ("no" if ok is False else "na")
            parts.append(f"<li><span class='{cls}'>{mark}</span>"
                         f"<span class='nm'>{esc(a.get('name'))}</span>"
                         f"<span>{esc(a.get('text') or '')}</span></li>")
        parts.append("</ul></div>")

    matrix = it.get("matrix")
    if matrix:
        parts.append("<div class='blk'><div class='blk-h'>"
                     f"{esc(matrix.get('title') or '矩阵测试')}</div>{matrix_html(matrix)}</div>")

    for ev in (it.get("evidence") or []):
        parts.append(f"<div class='blk'><div class='blk-h'>{esc(ev.get('title') or '证据')}</div>"
                     f"{matrix_html(ev)}</div>")

    packets = it.get("packets") or []
    if packets:
        parts.append("<div class='blk'><div class='blk-h'>请求体 / 响应头 / 响应体"
                     f"（{len(packets)} 条报文）</div>")
        for pk in packets:
            parts.append("<details class='pk'><summary>"
                         f"{esc(pk.get('title') or '报文')}</summary>")
            if pk.get("request"):
                parts.append("<div class='pk-b'><div class='pk-h'>请求体</div>"
                             f"<pre>{esc(pretty(pk.get('request')))}</pre></div>")
            hdrs = pk.get("headers") or {}
            if hdrs:
                parts.append("<div class='pk-b'><div class='pk-h'>响应头</div>"
                             "<table class='kv'><tbody>")
                for k, val in hdrs.items():
                    parts.append(f"<tr><td class='k'>{esc(k)}</td><td>{esc(val)}</td></tr>")
                parts.append("</tbody></table></div>")
            if pk.get("response") is not None:
                parts.append("<div class='pk-b'><div class='pk-h'>响应体</div>"
                             f"<pre>{esc(pretty(pk.get('response')))}</pre></div>")
            parts.append("</details>")
        parts.append("</div>")

    req = it.get("request")
    if req:
        head = f"{esc(req.get('method', 'POST'))} {esc(req.get('url', ''))}"
        parts.append(f"<div class='blk'><div class='blk-h'>请求体 · <span style='font-weight:400'>{head}</span></div>"
                     f"<pre>{esc(pretty(req.get('body')))}</pre></div>")

    resp = it.get("response")
    if resp:
        status = resp.get("status")
        parts.append("<div class='blk'><div class='blk-h'>"
                     f"响应体 · HTTP {esc(status)}</div>"
                     f"<pre>{esc(pretty(resp.get('body')))}</pre></div>")
        hdrs = resp.get("headers") or {}
        if hdrs:
            parts.append("<div class='blk'><div class='blk-h'>关键响应头</div><table class='kv'><tbody>")
            for k, val in hdrs.items():
                parts.append(f"<tr><td class='k'>{esc(k)}</td><td>{esc(val)}</td></tr>")
            parts.append("</tbody></table></div>")

    steps = it.get("steps") or []
    if steps:
        chips = []
        for s in steps:
            tone = s.get("tone")
            txt = s.get("text") or ""
            chips.append(f"<span class='chip'><b>{esc(s.get('label'))}</b> {esc(txt)}</span>")
        parts.append("<div class='blk'><div class='blk-h'>执行步骤</div>"
                     f"<div class='chips'>{''.join(chips)}</div></div>")

    note = it.get("note")
    if note:
        parts.append(f"<div class='blk'><div class='blk-h'>备注</div><div style='font-size:12.5px;color:#46536a'>{esc(note)}</div></div>")
    parts.append("</div></article>")
    return "".join(parts)


def build(data: dict, title: str, brand: str = "") -> str:
    meta = data.get("meta") or {}
    sm = dict(data.get("summary") or {})
    groups = data.get("groups") or []

    # 统计以用例本身为准：回执的 counts 是按模块算的，拼起来会对不上
    items_all = [it for g in groups for it in (g.get("items") or [])]
    counted = {"pass": 0, "fail": 0, "record": 0}
    for it in items_all:
        v = _norm(it.get("verdict"))
        if v == "PASS":
            counted["pass"] += 1
        elif v == "FAIL":
            counted["fail"] += 1
        else:
            counted["record"] += 1
    sm["cases"] = len(items_all)
    sm.update(counted)
    sm["rate"] = (counted["pass"] / len(items_all) * 100) if items_all else 0

    t_from, t_to = meta.get("started"), meta.get("finished")
    if t_from and t_to:
        ts = f"{t_from} → {t_to}"
    elif t_from:
        ts = f"{t_from} 起 · 用时 {meta.get('elapsed_sec', '—')}s"
    else:
        ts = meta.get("generated") or ""

    stats = [
        ("测试项", sm.get("cases", "—"), ""),
        ("通过", sm.get("pass", "—"), "ok"),
        ("未通过", sm.get("fail", "—"), "bad" if sm.get("fail") else ""),
        ("记录", sm.get("record", "—"), "warn" if sm.get("record") else ""),
        ("通过率", f"{sm['rate']:.1f}%" if isinstance(sm.get("rate"), (int, float)) else "—", ""),
        ("请求数", sm.get("requests", "—"), ""),
        ("用时", f"{meta.get('elapsed_sec')} s" if meta.get("elapsed_sec") else "—", ""),
    ]
    stat_html = "".join(
        f"<div class='stat {cls}'><div class='k'>{k}</div><div class='v'>{esc(v)}</div></div>"
        for k, v, cls in stats)

    nav, body = [], []
    for g in groups:
        items = g.get("items") or []
        counted = {"PASS": 0, "FAIL": 0, "RECORD": 0}
        for it in items:
            counted[_norm(it.get("verdict"))] = counted.get(_norm(it.get("verdict")), 0) + 1
        nav.append(f"<div class='nav-g'><div class='gt'><b>{esc(g.get('name'))}</b>"
                   f"<span>{len(items)} 项</span></div>")
        for it in items:
            tone = VERDICT.get(it.get("verdict", ""), ("", "muted"))[1]
            nav.append(f"<a href='#i-{esc(it.get('id'))}' data-nav='{esc(it.get('id'))}'>"
                       f"<span class='dot {tone}'></span>{esc(it.get('id'))} "
                       f"{esc(_short(it.get('title', '')))}</a>")
        nav.append("</div>")

        body.append(f"<h2 class='grp-h'>{esc(g.get('name'))}"
                    f"<span class='n'>{len(items)} 项"
                    f"{' · ' + esc(g['note']) if g.get('note') else ''}</span></h2>")
        body.extend(item_html(it) for it in items)

    return f"""<!doctype html><html lang='zh-CN'><head><meta charset='utf-8'>
<meta name='viewport' content='width=device-width,initial-scale=1'>
<title>{esc(title)} · {esc(meta.get('model', ''))}</title>
<style>
.src{{font-size:11px;padding:1px 6px;border-radius:4px;margin-left:8px;border:1px solid}}
.src-mock{{color:#92400e;background:#fef3c7;border-color:#fcd34d}}
.src-real{{color:#065f46;background:#d1fae5;border-color:#6ee7b7}}
{CSS_LIGHT}</style></head><body>
<div class='topbar'>
  <div class='left'>{"<span class='brand'>" + esc(brand) + "</span>" if brand else ""}
    <span class='model'>{esc(meta.get('model') or '未指定模型')}</span>
    {f"<span class='ts'>渠道 {esc(meta['channel'])}</span>" if meta.get('channel') else ""}
  </div>
  <div class='ts'>{esc(ts)}</div>
</div>
<div class='hero'>
  <h1>{esc(title)}</h1>
  <div class='sub'>{esc(meta.get('endpoint') or '')}
    {f" · {esc(meta['note'])}" if meta.get('note') else ""}
    {f" · 生成于 {esc(meta['generated'])}" if meta.get('generated') else ""}</div>
</div>
<div class='stats'>{stat_html}</div>
<div class='layout'>
  <aside class='nav'>{''.join(nav)}</aside>
  <main class='content'>{''.join(body)}</main>
</div>
<div class='foot'>{'%s测试报告' % esc(brand) if brand else '测试报告'} · 单文件离线可查</div>
<script>
(function () {{
  var links = Array.prototype.slice.call(document.querySelectorAll('.nav a'));
  var byId = {{}};
  links.forEach(function (a) {{ byId[a.dataset.nav] = a; }});
  var items = Array.prototype.slice.call(document.querySelectorAll('[data-item]'));
  var io = new IntersectionObserver(function (entries) {{
    entries.forEach(function (e) {{
      if (!e.isIntersecting) return;
      links.forEach(function (a) {{ a.classList.remove('on'); }});
      var a = byId[e.target.dataset.item];
      if (a) {{
        a.classList.add('on');
        var box = a.closest('.nav');
        var top = a.offsetTop - box.clientHeight / 2;
        box.scrollTo({{ top: Math.max(0, top), behavior: 'smooth' }});
      }}
    }});
  }}, {{ rootMargin: '-45% 0px -50% 0px', threshold: 0 }});
  items.forEach(function (it) {{ io.observe(it); }});
}})();
</script>
</body></html>"""


def _norm(v) -> str:
    return {"REC": "RECORD"}.get(v, v or "RECORD")


def _short(s: str, n: int = 22) -> str:
    s = "" if s is None else str(s)
    return s if len(s) <= n else s[:n] + "…"


def main() -> int:
    ap = argparse.ArgumentParser(description="品度云测试报告生成器")
    ap.add_argument("--data", required=True, help="报告 JSON")
    ap.add_argument("-o", "--out", required=True, help="输出 HTML")
    ap.add_argument("--title", default="测试报告")
    ap.add_argument("--brand", default="", help="顶栏品牌标记，留空则不显示")
    args = ap.parse_args()

    data = json.loads(Path(args.data).read_text(encoding="utf-8"))
    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(build(data, args.title, args.brand), encoding="utf-8")
    n = sum(len(g.get("items") or []) for g in data.get("groups") or [])
    print(f"HTML {out}  ({out.stat().st_size} B, 测试项 {n})")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
