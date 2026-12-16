#!/usr/bin/env python
# -*- coding: utf-8 -*-
r"""把 probe_thinking_switch.py 的 results.json 渲染成自包含 HTML 报告。

用法：
    python scripts/gen_report_thinking_switch.py --results _tasks/448_thinking_switch/results_v2.json
    python scripts/gen_report_thinking_switch.py --results <json> --out reports/2026-12/448_thinking_switch.html
    python scripts/gen_report_thinking_switch.py --results <json> --note "第一行" --note "第二行"

约定：报告落 reports/<YYYY-MM>/<渠道号>_<测试项>.html；无外链、无 Key、无外部字体，
单文件可直接归档/发人。--dry-run 只打印结论，不写文件。
"""
from __future__ import annotations

import argparse
import html
import io
import json
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
except Exception:  # pragma: no cover
    pass

CSS = """
:root{--ink:#1b1f24;--dim:#5b6672;--line:#e3e7ec;--bg:#f6f8fa;--card:#fff;
--ok:#0f7b3f;--okbg:#e8f6ee;--bad:#b3261e;--badbg:#fdeceb;--warn:#8a5300;--warnbg:#fff5e5;--acc:#14508c}
*{box-sizing:border-box}
body{margin:0;background:var(--bg);color:var(--ink);
font:15px/1.65 -apple-system,"Segoe UI","Microsoft YaHei",system-ui,sans-serif}
.wrap{max-width:1080px;margin:0 auto;padding:32px 22px 72px}
h1{font-size:25px;margin:0 0 6px;letter-spacing:.2px}
h2{font-size:18px;margin:34px 0 12px;padding-left:10px;border-left:4px solid var(--acc)}
h3{font-size:15px;margin:20px 0 8px;color:var(--acc)}
.sub{color:var(--dim);font-size:13.5px;margin:0}
.meta{display:flex;flex-wrap:wrap;gap:8px 26px;margin:16px 0 0;font-size:13.5px;color:var(--dim)}
.meta b{color:var(--ink);font-weight:600}
.card{background:var(--card);border:1px solid var(--line);border-radius:10px;padding:18px 20px;
margin:14px 0;box-shadow:0 1px 2px rgba(16,24,40,.04)}
.verdict{border-left:5px solid var(--ok);background:linear-gradient(0deg,#fff,#fbfefc)}
.verdict .big{font-size:17px;font-weight:700;margin:0 0 8px}
.verdict .big em{font-style:normal;background:var(--okbg);color:var(--ok);padding:1px 7px;border-radius:4px}
table{width:100%;border-collapse:collapse;font-size:13.5px;margin:6px 0 2px;font-variant-numeric:tabular-nums}
th,td{padding:8px 10px;border-bottom:1px solid var(--line);text-align:left;vertical-align:top}
th{background:#f2f5f8;font-weight:600;white-space:nowrap;font-size:12.5px;
letter-spacing:.3px;text-transform:uppercase;color:var(--dim)}
tbody tr:last-child td{border-bottom:none}
tbody tr:nth-child(even){background:#fafbfc}
.num{text-align:right;font-variant-numeric:tabular-nums}
.badge{display:inline-block;padding:1px 8px;border-radius:999px;font-size:12px;font-weight:600;white-space:nowrap}
.b-ok{background:var(--okbg);color:var(--ok)}
.b-bad{background:var(--badbg);color:var(--bad)}
.b-warn{background:var(--warnbg);color:var(--warn)}
code,kbd{font:12.5px/1.5 ui-monospace,SFMono-Regular,Consolas,monospace;
background:#f2f5f8;border:1px solid var(--line);border-radius:4px;padding:1px 5px}
pre{background:#0f1620;color:#d6e2ef;border-radius:8px;padding:12px 14px;overflow:auto;
font:12.5px/1.6 ui-monospace,Consolas,monospace;margin:8px 0}
pre.light{background:#f7f9fb;color:#22303f;border:1px solid var(--line)}
ul,ol{margin:8px 0 8px 20px;padding:0}li{margin:4px 0}
.foot{margin-top:38px;padding-top:14px;border-top:1px solid var(--line);
color:#8b95a1;font-size:12.5px}
.tag{font-size:12px;color:var(--dim)}
"""


def esc(v) -> str:
    return html.escape("" if v is None else str(v))


def status_of(row: dict) -> tuple[str, str, str]:
    """-> (徽章 css, 徽章文字, 说明)"""
    if row.get("variant") == "baseline":
        return "b-warn", "对照组", "不传任何思考开关，作为参照：思考默认开启"
    if row.get("thinking_off_ok") is True:
        return "b-ok", "关闭生效", "reasoning_content 与 reasoning_tokens 双归零，正文正常"
    if row.get("thinking_off_ok") is False:
        return "b-bad", "参数被忽略", "HTTP 200 但仍在思考：字段被接受、语义未生效"
    return "b-warn", "无有效回包", (row.get("error") or "")[:160]


def render(res: dict, extra_notes: list[str]) -> str:
    meta = res.get("meta") or {}
    rows = res.get("rows") or []
    ch = meta.get("channel", "")
    model = meta.get("model", "")
    site = meta.get("site", "")
    url = meta.get("url", "")
    ok_rows = [r for r in rows if r.get("thinking_off_ok") is True]
    dead = [r for r in rows if r.get("thinking_off_ok") is None]
    probe_rows = [r for r in rows if r.get("variant") != "baseline"]
    body_parts: list[str] = []

    # ---- 结论 ----
    single_body = len(rows) == 1 and rows[0].get("variant") == "body_file"
    if single_body:
        r0 = rows[0]
        if r0.get("thinking_off_ok") is True:
            big = ("自定义请求体实测：HTTP %s，思考已关闭，正文 %s 字，%s ms"
                   % (r0.get("http"), r0.get("content_chars"), r0.get("ms")))
        elif r0.get("thinking_off_ok") is False:
            big = ("自定义请求体实测：HTTP %s，但仍在思考（reasoning_tokens=%s）"
                   % (r0.get("http"), r0.get("reasoning_tokens")))
        else:
            big = "自定义请求体实测：无有效回包（HTTP %s）" % r0.get("http")
        cls = "verdict"
    elif ok_rows and not dead:
        names = "、".join("<code>%s</code>" % esc(r["variant"]) for r in ok_rows)
        others = [r for r in rows if r.get("thinking_off_ok") is False and r.get("variant") != "baseline"]
        big = "能关闭：%d / %d 个关思考参数真正生效（%s）" % (len(ok_rows), len(probe_rows), names)
        if others:
            big += "；其余 %d 个被静默忽略" % len(others)
        cls = "verdict"
    elif not ok_rows and not dead:
        big = "不能关闭：%d 个关思考参数全部被忽略" % len(probe_rows)
        cls = "verdict"
    else:
        big = "本次无效：%d / %d 个变体没有拿到有效回包，不下结论" % (len(dead), len(rows))
        cls = "verdict"
    body_parts.append(
        '<div class="card %s"><p class="big"><em>%s</em></p>'
        '<p class="sub">渠道 %s · 模型 <code>%s</code> · %s · 非流式 chat · 每变体 1 次请求，共 %s 次</p></div>'
        % (cls, big, esc(ch), esc(model), esc(site), esc(meta.get("requests", len(rows))))
    )

    # ---- 对照表 ----
    BASE_KEYS = {"model", "messages", "max_tokens", "stream"}
    tr = []
    for r in rows:
        bcls, btxt, _ = status_of(r)
        inject = {k: v for k, v in (r.get("request") or {}).items() if k not in BASE_KEYS}
        hint = ("<br><span class='tag'><code>%s</code></span>"
                % esc(json.dumps(inject, ensure_ascii=False).replace('"', ""))
                ) if inject else ""
        name_html = ("原样照发" if r.get("variant") == "body_file" else esc(r.get("variant")))
        tr.append(
            "<tr><td><code>%s</code>%s</td><td class='num'>%s</td><td class='num'>%s</td>"
            "<td class='num'>%s</td><td class='num'>%s</td><td class='num'>%s</td>"
            "<td>%s</td><td><span class='badge %s'>%s</span></td></tr>"
            % (name_html, hint, esc(r.get("http")), esc(r.get("ms")),
               esc(r.get("thinking_chars", "-")), esc(r.get("reasoning_tokens", "-")),
               esc(r.get("content_chars", "-")), esc(r.get("finish_reason") or "-"), bcls, btxt)
        )
    sec1_title = "实测结果" if single_body else "变体对照"
    body_parts.append(
        '<h2>1 · %s</h2><div class="card"><table><thead><tr>'
        "<th>%s</th><th class='num'>HTTP</th><th class='num'>耗时 ms</th>"
        "<th class='num'>思考字数</th><th class='num'>reasoning_tokens</th>"
        "<th class='num'>正文字数</th><th>finish_reason</th><th>判定</th>"
        "</tr></thead><tbody>%s</tbody></table>"
        "<p class='tag'>思考字数取 <code>choices[0].message.reasoning_content</code> 长度；"
        "reasoning_tokens 取 <code>usage.completion_tokens_details.reasoning_tokens</code>。"
        "两者同时为 0 才判「关闭生效」。</p></div>"
        % (sec1_title,
           "实际发出的请求体" if single_body else "变体（注入参数）",
           "".join(tr))
    )

    # ---- 逐变体证据 ----
    ev = []
    for r in rows:
        bcls, btxt, why = status_of(r)
        head = "请求 / 响应原文" if r.get("variant") == "body_file" else esc(r.get("variant"))
        chunk = ["<h3>%s <span class='badge %s'>%s</span></h3>" % (head, bcls, btxt)]
        if r.get("request"):
            chunk.append("<p class='tag'>请求原文（脱敏，无鉴权头）：</p><pre class='light'>%s</pre>"
                         % esc(json.dumps(r["request"], ensure_ascii=False, indent=2)))
        if r.get("thinking_off_ok") is None:
            chunk.append("<p class='tag'>错误原文：</p><pre>%s</pre>" % esc(r.get("error")))
        elif r.get("raw_response"):
            try:
                pretty = json.dumps(json.loads(r["raw_response"]), ensure_ascii=False, indent=2)
            except Exception:
                pretty = r["raw_response"]
            chunk.append("<p class='tag'>响应原文（%d 字节，逐字落盘）：</p><pre>%s</pre>"
                         % (len(r["raw_response"].encode("utf-8")), esc(pretty)))
            if r.get("content_full"):
                chunk.append("<p class='tag'>正文全文（%s 字，原样换行便于阅读）：</p><pre class='light'>%s</pre>"
                             % (esc(r.get("content_chars")), esc(r["content_full"])))
            if r.get("thinking_full"):
                chunk.append("<p class='tag'>reasoning_content 全文（%s 字）：</p><pre>%s</pre>"
                             % (esc(r.get("thinking_chars")), esc(r["thinking_full"])))
        else:
            chunk.append(
                "<p class='tag'>reasoning_content 片段（%s 字）：</p><pre>%s</pre>"
                "<p class='tag'>正文片段（%s 字）：</p><pre class='light'>%s</pre>"
                % (esc(r.get("thinking_chars")), esc(r.get("thinking_preview") or "（无）"),
                   esc(r.get("content_chars")), esc(r.get("content_preview") or "（无）"))
            )
        chunk.append("<p class='tag'>%s</p>" % esc(why))
        ev.append("".join(chunk))
    sec2_title = "请求与响应原文" if single_body else "逐变体证据"
    body_parts.append('<h2>2 · %s</h2><div class="card">%s</div>' % (sec2_title, "".join(ev)))

    # ---- 判据口径 ----
    body_parts.append(
        '<h2>3 · 判据口径</h2><div class="card"><ul>'
        "<li>关闭生效 = 无 <code>reasoning_content</code> 且 <code>reasoning_tokens</code> 为 0，"
        "同时正文非空、<code>finish_reason=stop</code>。</li>"
        "<li>HTTP 200 但仍在思考 = 字段被接受、语义未生效，属「静默忽略」，不能读成关成功。</li>"
        "<li>K3 类模型的「关」类用例按 <code>MUST_NOT_THINK</code> 判：400 或 200 仍思考都算合规；"
        "<b>200 且无思考</b>才需按渠道改写语义讨论。本报告只据实测现象判定该参数是否生效，"
        "契约归属由准入策略另行确认。</li></ul></div>"
    )

    # ---- 备注 / 踩坑 ----
    if extra_notes:
        body_parts.append(
            '<h2>4 · 执行备注</h2><div class="card"><ul>%s</ul></div>'
            % "".join("<li>%s</li>" % esc(n) for n in extra_notes)
        )
    q_label = "请求体文件" if meta.get("body_file") else "题面"
    q_val = meta.get("body_file") or meta.get("question") or "（无）"
    mt_val = "未指定（请求体未带该字段，走上游默认）" if meta.get("max_tokens") is None else meta.get("max_tokens")
    body_parts.append(
        '<h2>5 · 元信息</h2><div class="card"><table><tbody>'
        "<tr><th style='width:150px'>站点 / 入口</th><td>%s · <code>%s</code></td></tr>"
        "<tr><th>渠道 / 模型</th><td>%s · <code>%s</code></td></tr>"
        "<tr><th>%s</th><td>%s</td></tr>"
        "<tr><th>max_tokens</th><td>%s</td></tr>"
        "<tr><th>请求数</th><td>%s</td></tr>"
        "<tr><th>生成时间</th><td>%s</td></tr>"
        "<tr><th>结果文件</th><td><code>%s</code></td></tr>"
        "</tbody></table></div>"
        % (esc(site), esc(url), esc(ch), esc(model), esc(q_label), esc(q_val),
           esc(mt_val), esc(meta.get("requests", len(rows))),
           esc(meta.get("started_at")), esc(meta.get("results_path", "")))
    )

    title = "%s · %s 思考开关实测" % (ch, model)
    return (
        "<!doctype html><html lang='zh-CN'><head><meta charset='utf-8'>"
        "<meta name='viewport' content='width=device-width,initial-scale=1'>"
        "<title>%s</title><style>%s</style></head><body><div class='wrap'>"
        "<h1>%s</h1><p class='sub'>%s</p>"
        "<div class='meta'><span>渠道 <b>%s</b></span><span>模型 <b>%s</b></span>"
        "<span>站点 <b>%s</b></span><span>变体 <b>%s</b></span><span>请求 <b>%s</b></span>"
        "<span>生成 <b>%s</b></span></div>%s"
        "<div class='foot'>由 <code>scripts/gen_report_thinking_switch.py</code> 依据实测回包生成；"
        "报文已脱敏，不含鉴权头与令牌。</div></div></body></html>"
        % (esc(title), CSS, esc(title),
           esc("K3 能否关闭思考 —— 逐个参数实测，判「关」是否真的生效"),
           esc(ch), esc(model), esc(site), esc(len(rows)), esc(meta.get("requests", len(rows))),
           esc(time.strftime("%Y-%m-%d %H:%M")), "".join(body_parts))
    )


def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(description="思考开关 results.json → HTML 报告")
    ap.add_argument("--results", required=True, help="probe_thinking_switch.py 产出的 results.json")
    ap.add_argument("--out", default="", help="输出 html；默认 reports/<YYYY-MM>/<渠道>_thinking_switch.html")
    ap.add_argument("--note", action="append", default=[], help="执行备注，可重复")
    ap.add_argument("--dry-run", action="store_true")
    a = ap.parse_args(argv)

    src = Path(a.results)
    if not src.is_absolute():
        src = (Path.cwd() / src) if (Path.cwd() / src).exists() else (ROOT / src)
    if not src.exists():
        print("ERROR 找不到 %s" % src, file=sys.stderr)
        return 2
    res = json.loads(io.open(src, encoding="utf-8").read())
    res.setdefault("meta", {})["results_path"] = str(src)
    ch = res["meta"].get("channel") or "unknown"

    out = Path(a.out) if a.out else ROOT / "reports" / time.strftime("%Y-%m") / ("%s_thinking_switch.html" % ch)
    if not out.is_absolute():
        out = ROOT / out
    doc = render(res, a.note)

    ok = sum(1 for r in res.get("rows", []) if r.get("thinking_off_ok") is True)
    n = len(res.get("rows", []))
    print("rows=%d  关闭生效=%d  报告=%s" % (n, ok, out))
    if a.dry_run:
        print("(dry-run，未写文件)")
        return 0
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(doc, encoding="utf-8")
    print("written %d bytes -> %s" % (len(doc.encode("utf-8")), out))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
