# -*- coding: utf-8 -*-
"""渲染模块 02（上下文缓存）报告：按「测试项（C1..C5/X）→ 用例号」排序。

两种模式：
  · 计划模式（不给 --result）：只渲染 50 条用例的设计与判据，状态列显示「未跑」
  · 结果模式（给 --result run.json）：带上每条的实际判定与逐步观测

用法：
    python ci/render_m02_report.py --out reports/2026-12/m02_cache.html
    python ci/render_m02_report.py --result r.json --out reports/2026-12/166_m02_cache.html
"""
import argparse
import html
import io
import json
from collections import Counter, OrderedDict
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SPEC = ROOT / "ci" / "cases" / "m02_cache.json"

SECTIONS = OrderedDict([
    ("A", ("一、输入规模 · 300 token 下缓存是几块",
           "只测三协议的块粒度：一块是不是 256、有没有零头小块")),
    ("B", ("二、变体行为 · 动前缀的哪一段会失效",
           "前缀不动换后缀 / 尾追 / 改中部 / 改首字 / 换模型 / 换工具 / 流式")),
    ("C", ("三、多轮会话 · 历史是否逐轮累积",
           "同一会话续问，cached 应逐轮不降；改写历史应整段失效")),
    ("D", ("四、非法缓存参数 · 官方只认 implicit / 5m / 1h",
           "自编档位、类型错、未实现参数 —— 放行一个就说明有私有缓存层")),
    ("E", ("五、清除与横向影响",
           "官方无 DELETE/GET /caches；max_tokens、json_schema 会不会打断命中")),
    ("W", ("六、写入侧 · 写了多少、写没重复写、写到哪个桶",
           "cached 管读，这一组管写：冷写写入量是否 256 对齐、命中轮是否重复写入、"
           "1h 档位是否由 1h 桶自证、多轮是否只写增量")),
])

RULE_CN = {
    "MUST_200": ("200 接受", "ok"),
    "MUST_200_JSON": ("200 且 JSON", "ok"),
    "MUST_200_THINK": ("200 且带思考", "ok"),
    "MUST_400": ("400 拒绝", "bad"),
    "MUST_COLD_MISS": ("首次不命中", "acc"),
    "MUST_BLOCK_256": ("命中 1 × 256", "good"),
    "MUST_BLOCK_ALIGNED": ("命中 256 对齐", "good"),
    "MUST_CACHE_HIT": ("必须命中", "good"),
    "MUST_HIT_GROW": ("多轮累积", "good"),
    "MUST_MISS_AFTER_EDIT": ("改写即失效", "acc"),
    "MUST_HIT_FASTER": ("命中且提速", "good"),
    "MUST_TEXT_OK": ("正文完整", "ok"),
    "MUST_STATUS_SET": ("状态在集合内", "ok"),
    # 写入侧
    "MUST_WRITE_COLD": ("冷写有写入量", "good"),
    "MUST_STREAM_WRITE": ("流式回传写入量", "good"),
    "MUST_NO_REWRITE": ("命中轮不重写", "good"),
    "MUST_WRITE_BLOCK": ("写入 256 对齐", "good"),
    "MUST_WRITE_1H": ("1h 桶自证", "acc"),
    "MUST_WRITE_5M": ("只写 5m 桶", "ok"),
    "MUST_WRITE_DELTA": ("只写增量", "good"),
    "MUST_TOOL_NOT_TRUNCATED": ("工具参数完整", "ok"),
    "RECORD": ("只记录", "warn"),
}
VERDICT_CN = {"PASS": "通过", "FAIL": "失败", "RECORD": "记录", "ERROR": "异常", "SKIP": "未跑"}


def esc(s) -> str:
    return html.escape(str(s if s is not None else ""))


def sec_of(cid: str) -> str:
    return (cid.split("-", 1)[-1] or "X")[0]


def num_of(cid: str) -> int:
    digits = "".join(ch for ch in cid.split("-", 1)[-1] if ch.isdigit())
    return int(digits or 0)


def sort_key(cid: str):
    """测试项（A/B/C/D/E）→ 用例号 — 与脚本 case_sort_key 同一口径。"""
    order = {"A": 0, "B": 1, "C": 2, "D": 3, "E": 4, "W": 5}
    return (order.get(sec_of(cid), 9), num_of(cid), cid)


def group_of_row(case: dict, seq: int = 0) -> str:
    return sec_of(case["id"])


def obs_html(rec: dict) -> str:
    out = []
    for i, o in enumerate(rec.get("obs") or []):
        label = o.get("label") or f"#{i}"
        status = o.get("status")
        cached = o.get("cached")
        tok = o.get("tok")
        ms = o.get("ms")
        cls = "ok" if status == 200 else ("ng" if status and status >= 400 else "muted")
        cached_txt = "—" if cached is None else f"{cached}"
        hit = " chit" if (isinstance(cached, int) and cached > 0) else ""
        blk = ""
        if isinstance(cached, int) and cached > 0:
            blk = f'<span class="blk">{cached / 256:.2f} 块</span>'
        tok_txt = "" if tok is None else f' · in <b>{esc(tok)}</b>'
        writ = o.get("writ")
        writ_txt = ""
        if writ is not None:
            writ_txt = (f' · 写 <b class="cw">{esc(writ)}</b>'
                        + (f' <span class="blk">{writ / 256:.2f} 块</span>' if writ else ""))
        w1h = o.get("w1h")
        if w1h:
            writ_txt += f' · 1h <b class="cw">{esc(w1h)}</b>'
        out.append(f'<span class="step {cls}">{esc(label)} <b>{esc(status)}</b>'
                   f' · cached <b class="c{esc(cached_txt)}{hit}">{esc(cached_txt)}</b>{blk}'
                   f'{writ_txt}{tok_txt} · {esc(ms)}ms</span>')
    return "".join(out)


def render(spec: dict, result: dict | None = None) -> str:
    cases = spec["cases"]
    recs = {r["id"]: r for r in (result or {}).get("cases", [])}
    cnt = Counter(r["verdict"] for r in (result or {}).get("cases", []))
    total = len(cases)
    reqs = (result or {}).get("requests") or sum(len(c.get("steps") or [{}]) for c in cases)
    elapsed = (result or {}).get("elapsed_sec")
    model = (result or {}).get("model") or "kimi-k3.1-pro（计划）"
    base_url = ((result or {}).get("base") or "未指定渠道").replace("https://", "").replace("/v1", "")
    when = (result or {}).get("started") or datetime.now().strftime("%Y-%m-%d %H:%M")
    ran = bool(result)

    by_sec = OrderedDict((k, []) for k in SECTIONS)
    for c in sorted(cases, key=lambda x: sort_key(x["id"])):
        by_sec[group_of_row(c, 0)].append(c)

    cards = [
        ("用例", total, "muted"),
        ("通过", cnt.get("PASS", 0), "good"),
        ("记录", cnt.get("RECORD", 0), "warn"),
        ("失败", cnt.get("FAIL", 0), "bad"),
        ("异常", cnt.get("ERROR", 0), "bad"),
        ("请求数", reqs, "muted"),
        ("耗时", f"{elapsed:.0f}s" if elapsed else "—", "muted"),
    ]
    card_html = "".join(
        f'<div class="card {cls}"><div class="k">{esc(k)}</div><div class="v">{esc(v)}</div></div>'
        for k, v, cls in cards)

    rows = []
    for sec, (title, sub) in SECTIONS.items():
        group = by_sec.get(sec) or []
        if not group:
            continue
        ok = sum(1 for c in group if recs.get(c["id"], {}).get("verdict") == "PASS")
        rows.append(
            f'<tr class="sec"><td colspan="6"><span class="sname">{esc(title)}</span>'
            f'<span class="ssub">{esc(sub)}</span>'
            f'<span class="scnt">{len(group)} 条 · 通过 {ok} · 请求 {sum(len(c.get("steps") or [{}]) for c in group)}</span></td></tr>')
        for c in group:
            r = recs.get(c["id"]) or {}
            v = r.get("verdict", "SKIP")
            rule_txt, rule_cls = RULE_CN.get(c["rule"], (c["rule"], "muted"))
            detail = obs_html(r) if ran else ""
            if r.get("detail"):
                detail = f'<div class="d">{esc(r["detail"])}</div>' + detail
            steps = len(c.get("steps") or [{}])
            prefix = c.get("prefix_chars") or 0
            ptok = c.get("prefix_tokens")
            extra = []
            if ptok:
                extra.append(f"前缀约 {ptok} token")
            elif prefix:
                extra.append(f"前缀 {prefix} 字")
            if c.get("stream"):
                extra.append("流式")
            if c.get("mutate_head"):
                extra.append("改首字")
            extra_txt = " · ".join(extra)
            rows.append(
                f'<tr class="r-{v.lower()}">'
                f'<td class="cid">{esc(c["id"])}</td>'
                f'<td class="lv">{esc(c["level"])}</td>'
                f'<td class="ti">{esc(c["title"])}'
                f'{"<span class=ex>" + esc(extra_txt) + "</span>" if extra_txt else ""}</td>'
                f'<td class="ru {rule_cls}">{esc(rule_txt)}<span class="mono">{esc(c["rule"])}</span></td>'
                f'<td class="vd"><span class="tag {v.lower()}">{esc(VERDICT_CN.get(v, v))}</span>'
                f'<span class="stp">{steps} 请求</span></td>'
                f'<td class="dt">{detail}</td></tr>')

    rule_cnt = Counter(c["rule"] for c in cases)
    rule_html = "".join(
        f'<li><b>{esc(RULE_CN.get(r, (r, ""))[0])}</b> <span class="mono">{esc(r)}</span> ×{n}</li>'
        for r, n in rule_cnt.most_common())
    lv_cnt = Counter(c["level"] for c in cases)
    lv_html = " · ".join(f"{k} {v} 条" for k, v in sorted(lv_cnt.items()))

    banner = "" if ran else (
        '<div class="banner">计划视图：条目与判据已定稿，尚未在渠道上执行。'
        '执行后用 <span class="mono">--result</span> 重渲染即可得到带实际判定的报告。</div>')

    return f"""<!DOCTYPE html>
<html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>模块 02 上下文缓存 · {esc(base_url)}</title>
<style>
  :root {{ --bg:#0d1117; --panel:#161b22; --line:#21262d; --fg:#e6edf3; --dim:#8b949e;
          --good:#3fb950; --warn:#d29922; --bad:#f85149; --acc:#58a6ff; }}
  * {{ box-sizing:border-box; }}
  body {{ margin:0; background:var(--bg); color:var(--fg);
         font:14px/1.55 "Segoe UI","Microsoft YaHei",system-ui,sans-serif; }}
  header {{ padding:22px 32px 18px; border-bottom:1px solid var(--line);
           background:linear-gradient(180deg,#161b22,#0d1117); }}
  h1 {{ margin:0 0 6px; font-size:19px; font-weight:650; letter-spacing:.2px; }}
  .meta {{ color:var(--dim); font-size:12.5px; }}
  .meta b {{ color:var(--fg); font-weight:600; }}
  .cards {{ display:flex; gap:10px; padding:16px 32px 4px; flex-wrap:wrap; }}
  .card {{ min-width:92px; padding:10px 14px; background:var(--panel); border:1px solid var(--line);
          border-radius:8px; }}
  .card .k {{ color:var(--dim); font-size:11.5px; letter-spacing:.4px; }}
  .card .v {{ font-size:20px; font-weight:650; margin-top:2px; }}
  .card.good .v {{ color:var(--good); }} .card.bad .v {{ color:var(--bad); }}
  .card.warn .v {{ color:var(--warn); }} .card.muted .v {{ color:var(--fg); }}
  .banner {{ margin:14px 32px 0; padding:10px 14px; border:1px dashed var(--line);
            border-radius:8px; color:var(--dim); font-size:12.5px; background:#10151c; }}
  .wrap {{ padding:18px 32px 40px; }}
  table {{ width:100%; border-collapse:collapse; }}
  th {{ text-align:left; font-size:11.5px; color:var(--dim); font-weight:600;
       padding:8px 10px; border-bottom:1px solid var(--line); letter-spacing:.4px; }}
  td {{ padding:9px 10px; border-bottom:1px solid #1a1f26; vertical-align:top; }}
  tr.sec td {{ background:#121821; padding:12px 10px; border-top:1px solid var(--line); }}
  .sname {{ font-weight:650; font-size:13.5px; }}
  .ssub {{ color:var(--dim); font-size:12px; margin-left:10px; }}
  .scnt {{ float:right; color:var(--dim); font-size:12px; }}
  .cid {{ font-family:Consolas,monospace; font-size:12.5px; color:var(--acc); white-space:nowrap; }}
  .lv {{ font-size:12px; color:var(--dim); }}
  .ti {{ font-size:13px; }}
  .ex {{ display:block; color:var(--dim); font-size:11.5px; margin-top:3px; }}
  .ru {{ font-size:12px; white-space:nowrap; }}
  .ru .mono {{ display:block; color:var(--dim); font-size:10.5px; margin-top:2px; }}
  .ru.ok {{ color:#7ee787; }} .ru.bad {{ color:#ff7b72; }} .ru.good {{ color:var(--good); }}
  .ru.acc {{ color:var(--acc); }} .ru.warn {{ color:var(--warn); }}
  .tag {{ display:inline-block; padding:1px 8px; border-radius:20px; font-size:11.5px; }}
  .tag.pass {{ background:#12351f; color:#7ee787; }}
  .tag.fail, .tag.error {{ background:#3d1618; color:#ff7b72; }}
  .tag.record {{ background:#3a2d10; color:#e3b341; }}
  .tag.skip {{ background:#1c2128; color:var(--dim); }}
  .stp {{ display:block; color:var(--dim); font-size:11px; margin-top:3px; }}
  .dt {{ font-size:11.5px; color:var(--dim); }}
  .dt .d {{ color:#c9d1d9; margin-bottom:3px; }}
  .step {{ display:inline-block; margin:0 8px 4px 0; padding:1px 7px; border-radius:5px;
          background:#161b22; border:1px solid var(--line); }}
  .step.ok b {{ color:#7ee787; }} .step.ng b {{ color:#ff7b72; }}
  .step b.c0 {{ color:var(--dim); }} .step b.chit {{ color:var(--good); }}
  .blk {{ color:#d2a8ff; font-size:10.5px; margin-left:4px; }}
 .cw {{ color:#7ee787; }}
  .mono {{ font-family:Consolas,monospace; }}
  .foot {{ padding:0 32px 40px; color:var(--dim); font-size:12px; }}
  .foot h3 {{ font-size:12.5px; color:var(--fg); margin:18px 0 6px; }}
  .foot ul {{ margin:0; padding-left:18px; }}
  .foot li {{ margin:3px 0; }}
</style></head><body>
<header>
  <h1>模块 02 · 上下文缓存（块粒度 256 / 变体行为 / 多轮 / 非法参数）</h1>
  <div class="meta">
    渠道 <b>{esc(base_url)}</b> ｜ 模型 <b>{esc(model)}</b> ｜ 时间 <b>{esc(when)}</b>
    ｜ 用例 <b>{total}</b> 条 / <b>{reqs}</b> 请求 ｜ {esc(lv_html)}
    ｜ 用例源 <span class="mono">ci/cases/m02_cache.json</span>
  </div>
</header>
<div class="cards">{card_html}</div>
{banner}
<div class="wrap"><table>
<thead><tr><th style="width:92px">用例号</th><th style="width:44px">级别</th>
<th>用例</th><th style="width:132px">判据</th><th style="width:96px">结果</th>
<th style="width:38%">观测（每步 status / cached / 耗时）</th></tr></thead>
<tbody>{''.join(rows)}</tbody></table></div>
<div class="foot">
  <h3>判据含义</h3>
  <ul>{rule_html}</ul>
  <h3>口径来源</h3>
  <ul>
    <li>块粒度：官方口径为 <span class="mono">256 token</span> 一块（不足一块不可命中）。A 组把输入压在 ≈300 token，只验证"一块是不是 256、有没有零头"。</li>
    <li>mode 只认 <span class="mono">implicit</span>；ttl 只认 <span class="mono">5m</span> / <span class="mono">1h</span>；<span class="mono">prompt_cache_breakpoint</span> 属未实现参数，注入应 400。</li>
    <li>命中记账：Chat <span class="mono">prompt_tokens_details.cached_tokens</span>；Responses <span class="mono">input_tokens_details.cached_tokens</span>；Messages <span class="mono">cache_read_input_tokens</span>。</li>
    <li>官方无 <span class="mono">DELETE /caches</span>、<span class="mono">GET /caches</span>；缓存按 org 隔离、不跨模型共享。</li>
    <li>RECORD 不是及格：这条口径官方没承诺，先看数据再定标准。</li>
  </ul>
</div>
</body></html>"""


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="渲染模块 02 上下文缓存报告")
    ap.add_argument("--spec", default=str(SPEC))
    ap.add_argument("--result", default="", help="执行回执 JSON；不给则渲染计划视图")
    ap.add_argument("--out", required=True)
    args = ap.parse_args(argv)

    spec = json.load(io.open(args.spec, encoding="utf-8"))
    result = json.load(io.open(args.result, encoding="utf-8")) if args.result else None
    html_txt = render(spec, result)
    Path(args.out).parent.mkdir(parents=True, exist_ok=True)
    io.open(args.out, "w", encoding="utf-8", newline="\n").write(html_txt)
    print(f"{args.out}  {len(html_txt)} 字节  用例 {len(spec['cases'])}"
          + (f"  结果 {args.result}" if args.result else "  计划视图"))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
