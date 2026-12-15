# -*- coding: utf-8 -*-
"""模块 02 · 写入侧专用报告（对齐 scripts/缓存写入功能测试脚本.py 的表形）。

旧脚本的呈现方式：用例 × 协议 × 流式 的矩阵，每格一个判定，明细里逐步给出
HTTP / 写入 / 读 / 5m / 1h —— 这里照搬这个形状，只是换成 HTML。

用法：
  python ci/render_m02_write.py --spec ci/cases/m02_cache.json --out reports/2026-12/m02_cache_write_plan.html
  python ci/render_m02_write.py --spec ci/cases/m02_cache.json --result temp/_m02_mock.json --out reports/2026-12/m02_cache_write.html
"""
from __future__ import annotations

import argparse
import html
import json
from collections import Counter, OrderedDict
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

BASES = OrderedDict([
    ("W-01", ("主干：冷写 → 热读 → 复读", "命中轮不得再写入（不重复计费）")),
    ("W-02", ("1h 档位自证", "1h 桶写入量必须 >0，只写 5m 桶即静默降级")),
    ("W-03", ("档位切换 5m→1h", "切档后只该命中既有块，不该重写")),
    ("W-04", ("严格拒绝", "ttl=1H / mode=123 / ttl=300 / mode=readonly → 400 且点名字段")),
    ("W-05", ("宽容降级", "ttl=\"\" / 30m / mode=null / ttl=null → 200 且照常写入")),
    ("W-06", ("多轮增量", "第二轮只写新增部分，writ < 输入 token")),
    ("W-07", ("messages 静默接受", "cache_control 非法值官方吞掉仍 200")),
    ("W-08", ("8 路并发抢写", "同时冷写只该落 1 份，命中轮不再写（旧脚本 conc=8）")),
])

PROTOS = [("chat", "Chat"), ("messages", "Messages"), ("responses", "Responses")]
VERDICT_CN = {"PASS": "通过", "FAIL": "失败", "RECORD": "记录", "ERROR": "异常", "SKIP": "未跑"}
VC = {"PASS": "ok", "FAIL": "bad", "RECORD": "warn", "ERROR": "bad", "SKIP": "muted"}


def esc(s) -> str:
    return html.escape(str(s if s is not None else ""))


def base_of(cid: str) -> str:
    """M02-W-04-CN → W-04"""
    tail = cid.split("-", 1)[-1]          # W-04-CN
    parts = tail.split("-")
    return "-".join(parts[:2]) if len(parts) >= 2 else tail


def proto_stream(cid: str) -> tuple[str, str]:
    tail = cid.rsplit("-", 1)[-1]          # CN / CS / MN / MS / RN / RS
    m = {"C": "chat", "M": "messages", "R": "responses"}
    return m.get(tail[:1], "chat"), ("流式" if tail[1:] == "S" else "非流式")


def cell(rec: dict | None) -> str:
    if not rec:
        return '<td class="cell na">—</td>'
    v = rec.get("verdict", "SKIP")
    obs = rec.get("obs") or []
    bits = []
    if obs and (obs[0].get("n") or 1) > 1:          # 并发步骤：看「几路写了几份」
        first, last = obs[0], obs[-1]
        bits.append(f"{first['n']}路 写{first.get('writeN')}/读{first.get('readN')}")
        if len(obs) > 1:
            bits.append(f"→写{last.get('writeN')}/读{last.get('readN')}")
    elif obs:
        first, last = obs[0], obs[-1]
        if first.get("status") not in (200, None):
            bits.append(f"首{fist_status(first)}")
        elif first.get("writ") is not None:
            bits.append(f"写{first['writ']}")
        if len(obs) > 1:
            if last.get("cached") is not None:
                bits.append(f"→读{last['cached']}/写{last.get('writ')}")
        elif last.get("cached") is not None:
            bits.append(f"读{last['cached']}")
        one1h = next((o["w1h"] for o in obs if o.get("w1h")), 0)
        if one1h:
            bits.append(f"1h{one1h}")
    tail = " ".join(bits[:3])
    return (f'<td class="cell"><span class="pill {VC.get(v, "muted")}">{VERDICT_CN.get(v, v)}</span>'
            f'<span class="num">{esc(tail)}</span></td>')


def fist_status(o: dict) -> str:
    return esc(o.get("status"))


def detail_row(rec: dict) -> str:
    obs = rec.get("obs") or []
    steps = []
    for o in obs:
        w = o.get("writ")
        c = o.get("cached")
        parts = [f'<b>{esc(o.get("label"))}</b>',
                 f'<span class="s">{esc(o.get("status"))}</span>']
        if (o.get("n") or 1) > 1:                   # 并发步：几路写了几份、几路命中
            parts.append(f'{o["n"]}路 写<b class="cw">{esc(o.get("writeN"))}</b>'
                         f'/读<b class="cr">{esc(o.get("readN"))}</b>')
            steps.append('<span class="step">' + " ".join(parts) + "</span>")
            continue
        if w is not None:
            parts.append(f'写<b class="cw">{esc(w)}</b>')
        if c is not None:
            parts.append(f'读<b class="cr">{esc(c)}</b>')
        if o.get("w5m"):
            parts.append(f'5m<b>{esc(o.get("w5m"))}</b>')
        if o.get("w1h"):
            parts.append(f'1h<b class="c1h">{esc(o.get("w1h"))}</b>')
        steps.append('<span class="step">' + " ".join(parts) + "</span>")
    v = rec.get("verdict", "SKIP")
    return ("<tr>"
            f'<td class="mono">{esc(rec["id"])}</td>'
            f'<td class="mono">{esc(rec.get("proto"))}</td>'
            f'<td>{"流式" if rec.get("stream") else "非流式"}</td>'
            f'<td>{"".join(steps)}</td>'
            f'<td><span class="pill {VC.get(v, "muted")}">{VERDICT_CN.get(v, v)}</span></td>'
            f'<td class="reason">{esc((rec.get("detail") or "").split("｜")[0])}</td>'
            "</tr>")


def render(spec: dict, result: dict | None) -> str:
    cases = [c for c in spec["cases"] if c["id"].startswith("M02-W-")]
    recs = {r["id"]: r for r in (result or {}).get("cases", [])}
    for c in cases:
        p, st = proto_stream(c["id"])
        c["_p"], c["_s"] = p, st
        if c["id"] in recs:
            recs[c["id"]].setdefault("proto", p)
            recs[c["id"]].setdefault("stream", st == "流式")
    cnt = Counter(r["verdict"] for r in recs.values())
    reqs = (result or {}).get("requests") or sum(len(c.get("steps") or [{}]) for c in cases)
    elapsed = (result or {}).get("elapsed_sec")
    model = (result or {}).get("model") or "kimi-k3.1-pro（计划）"
    base_url = (result or {}).get("base") or "未指定渠道"
    when = (result or {}).get("started") or datetime.now().strftime("%Y-%m-%d %H:%M")
    ran = bool(result)

    # 矩阵：行=基线用例，列=协议×流式
    grid = OrderedDict()
    for b in BASES:
        grid[b] = {}
    for c in cases:
        grid.setdefault(base_of(c["id"]), {})[(c["_p"], c["_s"])] = c

    head_cols = "".join(f'<th>{esc(n)}<br><span class="th2">{"非流式" if s == "非流式" else "流式"}</span></th>'
                        for p, n in PROTOS for s in ("非流式", "流式"))

    rows = []
    for b, (title, sub) in BASES.items():
        cells = []
        for p, _ in PROTOS:
            for s in ("非流式", "流式"):
                c = grid.get(b, {}).get((p, s))
                cells.append(cell(recs.get(c["id"]) if c else None))
        rows.append(f'<tr><td class="bname"><b>{b}</b> {esc(title)}<div class="sub">{esc(sub)}</div></td>'
                    + "".join(cells) + "</tr>")

    wrecs = [r for k, r in recs.items() if k.startswith("M02-W-")]
    detail = "".join(detail_row(r) for r in sorted(wrecs, key=lambda r: r["id"])) or \
             '<tr><td colspan="6" class="na">计划视图：尚无结果</td></tr>'

    return f"""<!doctype html><html lang="zh-CN"><head><meta charset="utf-8">
<title>模块 02 写入侧 · {esc(base_url)}</title>
<style>
:root{{--bg:#0b0d12;--ink:#e6edf3;--dim:#8b949e;--line:#232a36;--card:#12161f;
 --good:#3fb950;--bad:#f85149;--warn:#d29922;--acc:#58a6ff;--mono:ui-monospace,Consolas,monospace;}}
*{{box-sizing:border-box}}
body{{margin:0;background:var(--bg);color:var(--ink);font:14px/1.6 -apple-system,"Segoe UI",system-ui,"Microsoft YaHei",sans-serif}}
header{{padding:22px 28px 12px;border-bottom:1px solid var(--line)}}
h1{{margin:0 0 6px;font-size:20px;font-weight:650;letter-spacing:.2px}}
.meta{{color:var(--dim);font-size:12.5px}}
.cards{{display:flex;gap:12px;padding:16px 28px;flex-wrap:wrap}}
.card{{background:var(--card);border:1px solid var(--line);border-radius:10px;padding:10px 16px;min-width:96px}}
.card b{{display:block;font-size:22px;line-height:1.2}}
.card span{{color:var(--dim);font-size:12px}}
.wrap{{padding:6px 28px 40px}}
h2{{font-size:15px;margin:26px 0 10px;font-weight:600}}
table{{width:100%;border-collapse:collapse;background:var(--card);border:1px solid var(--line);border-radius:10px;overflow:hidden}}
th,td{{padding:9px 11px;border-bottom:1px solid var(--line);vertical-align:top}}
th{{background:#151b26;font-size:12.5px;text-align:left;font-weight:600;white-space:nowrap}}
.th2{{color:var(--dim);font-weight:400;font-size:11px}}
tr:last-child td{{border-bottom:none}}
td.cell{{text-align:center;min-width:112px}}
.bname{{min-width:210px}}
.sub{{color:var(--dim);font-size:11.5px;margin-top:2px}}
.num{{display:block;color:var(--dim);font:11px var(--mono);margin-top:3px}}
.na{{color:var(--dim);text-align:center}}
.pill{{display:inline-block;padding:1px 8px;border-radius:999px;font-size:12px;border:1px solid}}
.pill.ok{{color:var(--good);border-color:#1f6f36;background:#0f2417}}
.pill.bad{{color:var(--bad);border-color:#7d2424;background:#2a1213}}
.pill.warn{{color:var(--warn);border-color:#6b4c14;background:#241c0e}}
.pill.muted{{color:var(--dim);border-color:var(--line)}}
.mono{{font-family:var(--mono);font-size:12.5px}}
.step{{display:inline-block;margin:0 6px 4px 0;padding:1px 7px;border:1px solid var(--line);border-radius:6px;font:11.5px var(--mono)}}
.step .s{{color:var(--dim)}}
.cw{{color:#7ee787}} .cr{{color:var(--acc)}} .c1h{{color:#d2a8ff}}
.reason{{color:#c9d1d9;font-size:12.5px}}
.foot{{color:var(--dim);font-size:12px;padding:0 28px 30px}}
code{{font-family:var(--mono);background:#151b26;padding:1px 5px;border-radius:4px}}
</style></head><body>
<header>
 <h1>模块 02 · 写入侧（缓存写入量 / 不重复计费 / 档位桶）</h1>
 <div class="meta">{esc(base_url)} · {esc(model)} · {esc(when)} · {"实测" if ran else "计划视图（未跑）"}</div>
</header>
<div class="cards">
 <div class="card"><b>{len(cases)}</b><span>用例</span></div>
 <div class="card"><b>{cnt.get("PASS", 0)}</b><span>通过</span></div>
 <div class="card"><b>{cnt.get("RECORD", 0)}</b><span>记录</span></div>
 <div class="card"><b>{cnt.get("FAIL", 0)}</b><span>失败</span></div>
 <div class="card"><b>{reqs}</b><span>请求数</span></div>
 <div class="card"><b>{f"{elapsed:.0f}s" if elapsed else "—"}</b><span>耗时</span></div>
</div>
<div class="wrap">
 <h2>一、矩阵（用例 × 协议 × 流式）</h2>
 <table><colgroup><col style="width:230px"></colgroup><thead><tr><th>用例</th>{head_cols}</tr></thead>
 <tbody>{"".join(rows)}</tbody></table>

 <h2>二、明细（逐步给 HTTP / 写入 / 读 / 分桶）</h2>
 <table><colgroup><col style="width:120px"><col style="width:92px"><col style="width:66px"><col><col style="width:70px"><col style="width:280px"></colgroup><thead><tr><th>用例</th><th>协议</th><th>流式</th><th>步骤</th><th>判定</th><th>依据</th></tr></thead>
 <tbody>{detail}</tbody></table>
</div>
<div class="foot">判据口径：<code>cached</code> 管读、<code>writ</code> 管写；写入量取
<code>cache_write_tokens</code> / <code>cache_creation_input_tokens</code>，分桶取
<code>cache_creation.ephemeral_5m/1h_input_tokens</code>。1h 档位只看桶，不看等待时长。</div>
</body></html>"""


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--spec", default="ci/cases/m02_cache.json")
    ap.add_argument("--result")
    ap.add_argument("--out", required=True)
    a = ap.parse_args()
    spec = json.loads((ROOT / a.spec).read_text(encoding="utf-8"))
    result = json.loads(Path(a.result).read_text(encoding="utf-8")) if a.result else None
    out = Path(a.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    body = render(spec, result)
    out.write_text(body, encoding="utf-8", newline="\n")
    print(f"{out}  {len(body.encode('utf-8'))} 字节  写入侧用例 "
          f"{sum(1 for c in spec['cases'] if c['id'].startswith('M02-W-'))}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())


