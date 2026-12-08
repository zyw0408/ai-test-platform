"""官方接口实测记录 → 单页 HTML（对齐《模型测试报告》版式，纯静态、无 JS）。

为什么不用那套 skill 脚本直接出：它生成的是**单文件交互版**（内联 <style> + <script>），
而 Jenkins 归档视图强制 `Content-Security-Policy: sandbox allow-same-origin;
default-src 'none'; style-src 'self'` —— 内联样式与脚本一律被拦，页面会退化成纯文本、
用例详情永远空白。所以这里保留它的版式语言（深色头图、统计卡、分组进度条、请求/响应两栏），
但**样式走外部 css、交互改成锚点跳转**，在 Jenkins 里点开就是渲染好的。

内容口径：**只记录官方接口的真实表现**（发了什么、回了什么、观测到什么），
不与报告判定做对照，也不给达标结论。

用法：
    python ci/build_official_report.py reports/2026-12/354_official_baseline.json \
        --catalog scripts/admission_cases_vendor119.json \
        -o reports/2026-12/354_official_baseline.html
"""
from __future__ import annotations

import argparse
import html
import json
import re
import sys
from pathlib import Path

CSS = """*{margin:0;padding:0;box-sizing:border-box}
body{font-family:-apple-system,'Segoe UI','Microsoft YaHei',sans-serif;background:#f4f6f9;color:#1f2937;font-size:14px;line-height:1.62}
.wrap{max-width:1280px;margin:0 auto;padding:18px}
header.top{background:linear-gradient(135deg,#16324f,#1e6bb8);color:#fff;border-radius:12px;padding:24px 28px;box-shadow:0 3px 14px rgba(15,23,42,.18)}
header.top h1{font-size:21px;font-weight:600}
header.top h1 .sub{font-size:12px;font-weight:400;opacity:.78;margin-left:10px}
.meta-chips{display:flex;flex-wrap:wrap;gap:8px;margin-top:15px}
.chip{background:rgba(255,255,255,.14);border:1px solid rgba(255,255,255,.22);border-radius:6px;padding:4px 10px;font-size:12px}
.chip b{font-weight:600}
.cards{display:grid;grid-template-columns:repeat(auto-fit,minmax(140px,1fr));gap:12px;margin-top:16px}
.card{background:#fff;border-radius:10px;padding:15px 16px;box-shadow:0 1px 4px rgba(0,0,0,.07);border:1px solid #e5e7eb}
.card .num{font-size:27px;font-weight:700;line-height:1.2}
.card .lbl{font-size:12px;color:#6b7280;margin-top:3px}
.card.ok .num{color:#16a34a}.card.warn .num{color:#d97706}.card.bad .num{color:#dc2626}
.card.grey .num{color:#64748b}.card.blue .num{color:#1e6bb8}
.panel{background:#fff;border-radius:10px;padding:16px 18px;margin-top:14px;box-shadow:0 1px 4px rgba(0,0,0,.07);border:1px solid #e5e7eb}
.panel>h3{font-size:14px;color:#0f172a;margin-bottom:12px}
.modrow{display:grid;grid-template-columns:210px 1fr 190px;gap:12px;align-items:center;padding:7px 0;border-bottom:1px dashed #eef0f3}
.modrow:last-child{border-bottom:none}
.modname{font-weight:600;font-size:13px}
.modname a{color:#16324f;text-decoration:none}
.modname .cnt{font-weight:400;color:#6b7280;font-size:12px;margin-left:6px}
table.bar{width:100%;border-collapse:collapse;height:10px;table-layout:fixed;background:#e5e7eb;border-radius:5px;overflow:hidden}
table.bar td{padding:0;height:10px}
table.bar td.p{background:#22c55e}table.bar td.w{background:#f59e0b}
table.bar td.f{background:#ef4444}table.bar td.e{background:#94a3b8}
.modstat{font-size:12px;color:#4b5563;text-align:right}
.modstat .p{color:#16a34a}.modstat .w{color:#d97706}.modstat .f{color:#dc2626}.modstat .e{color:#64748b}
h2.group{font-size:16px;color:#0f172a;margin:24px 0 4px;padding-left:10px;border-left:5px solid #1e6bb8}
h2.group .gsub{font-size:12px;color:#6b7280;font-weight:400;margin-left:8px}
.case{background:#fff;border-radius:10px;border:1px solid #e5e7eb;box-shadow:0 1px 4px rgba(0,0,0,.06);margin-top:10px;overflow:hidden}
.case-h{display:flex;align-items:center;gap:10px;flex-wrap:wrap;padding:11px 16px;background:#fbfcfd;border-bottom:1px solid #eef0f3}
.badge{font-size:12px;font-weight:700;border-radius:5px;padding:2px 9px;color:#fff;font-variant-numeric:tabular-nums}
.badge.s2{background:#16a34a}.badge.s4{background:#d97706}.badge.s5{background:#dc2626}.badge.s0{background:#64748b}
.case-h .t{font-weight:600;font-size:14px;color:#0f172a}
.case-h .id{font-family:Consolas,monospace;color:#1e6bb8;font-weight:700}
.tag{background:#eef2f7;border-radius:4px;padding:2px 8px;font-size:11.5px;color:#475569}
.spacer{margin-left:auto}
.two{display:grid;grid-template-columns:300px 1fr;gap:0}
.two>.col{padding:12px 16px}
.case>.col{padding:12px 16px}
.two>.col+.col{border-left:1px solid #eef0f3}
.col h4{font-size:12px;color:#64748b;margin-bottom:8px;letter-spacing:.3px}
table.kv{width:100%;border-collapse:collapse}
table.kv td{border:1px solid #eef0f3;padding:3px 8px;font-size:12px;vertical-align:top;word-break:break-word}
table.kv td.k{width:42%;color:#475569;background:#f8fafc;white-space:nowrap}
pre{background:#f8fafc;color:#334155;border:1px solid #e5e7eb;border-radius:8px;padding:10px 12px;font-family:Consolas,monospace;font-size:12px;white-space:pre-wrap;word-break:break-all;max-height:280px;overflow:auto;line-height:1.5}
pre.mono-light{background:#f8fafc;color:#334155;border:1px solid #e5e7eb}
.obs{padding:12px 16px;border-top:1px solid #eef0f3;background:#fcfdff}
.obs h4{font-size:12px;color:#64748b;margin-bottom:8px}
.obs-row{display:grid;grid-template-columns:170px 1fr;gap:10px;padding:5px 0;border-bottom:1px dashed #f0f1f3;align-items:start}
.obs-row:last-child{border-bottom:none}
.obs-row .op{font-family:Consolas,monospace;font-size:11.5px;color:#1e6bb8;word-break:break-all}
.obs-row code{display:block;background:#f8fafc;border:1px solid #eef0f3;border-radius:5px;padding:4px 8px;font-family:Consolas,monospace;font-size:11.5px;color:#334155;white-space:pre-wrap;word-break:break-all}
.note{color:#64748b;font-size:12.5px;padding:10px 16px;background:#fbfcfd;border-top:1px solid #eef0f3}
footer{color:#94a3b8;font-size:12px;text-align:center;padding:20px}
@media (max-width:860px){.two{grid-template-columns:1fr}.two>.col+.col{border-left:none;border-top:1px solid #eef0f3}.modrow{grid-template-columns:1fr}}
"""

GROUP_LABEL = {
    "P": ("性能指标", "TTFT / TPOT 等延迟采样"),
    "C": ("契约与错误码", "Chat API 参数校验、错误码、边界行为"),
    "M": ("消息与内容块", "多模态内容块、工具调用与流式事件"),
    "R": ("Responses 协议", "Responses API 文本/推理/结构化输出"),
}
ORDER = ["P", "C", "M", "R"]

# 报告 PDF 抽文时标题被截断成半句（"… 只加temperature = 0.6 。模型 参"），
# 这里只做「去掉场景描述、留下名称」的清理；清理不掉的个别项手工补正。
SCENE = re.compile(
    r"\s(?=(将|只加|仅|传|在|用|设|发|复|给|按|省略|记录|核对|查询|要求|让|打开|修改|替换|移除|保留|触发|"
    r"保持|构造|对照|复用|改动|删除|上传|编码|解析|断|读|跑|拿|查|改|加|先|再|声明|回传|原样|以匹配|只在|"
    r"引用|通过|随图|确保|使|回|对C-|对|把|检查|比对|沿用|窗口内|发送|请求|返回|再发起|改回|不传|非流式|"
    r"流式|窗口|1h|5m|该档|注入|移除本轮|改为|替换为))"
)
JUNK_TAIL = re.compile(r"(\s*·.*)$|(\s*HTTP\s*\d*\s*)$")
TITLE_FIX = {
    "C-032": "SSE 传输结束",
    "C-038": "总 Token 用量",
    "C-084": "system 注入工具",
    "R-005": "响应 Token 用量",
}


def clean_title(t: str, cid: str = "") -> str:
    t = re.sub(r"[\s\u00a0\u3000]+", " ", t or "").strip().replace(" 。", "。")
    t = t.replace("top_logprob s", "top_logprobs").replace("safety_ident ifier", "safety_identifier")
    t = JUNK_TAIL.sub("", t)
    if "。" in t:
        head = t.split("。")[0]
        if len(head) >= 4:
            t = head
    m = SCENE.search(t)
    if m and m.start() >= 4:
        t = t[: m.start()]
    t = re.sub(r"[\s，,、。·]+$", "", t)
    t = re.sub(r"([A-Za-z]) ([A-Za-z]{2,})", r"\1\2", t)
    return TITLE_FIX.get(cid) or re.sub(r"[\s\u00a0\u3000]+", " ", t).strip()


def esc(v) -> str:
    return html.escape("" if v is None else str(v))


def status_bucket(http_status, verdict: str, obs: dict) -> tuple[str, str]:
    """返回 (css 类, 徽章文字)。只描述事实，不下结论。"""
    st = (obs or {}).get("status") or (http_status or {}).get("status") or 0
    if st:
        if 200 <= st < 300:
            return "s2", f"HTTP {st}"
        if 400 <= st < 500:
            return "s4", f"HTTP {st}"
        if st >= 500:
            return "s5", f"HTTP {st}"
        return "s0", f"HTTP {st}"
    if verdict == "GATED":
        return "s0", "未开闸"
    if verdict == "SKIP":
        return "s0", "未执行"
    if verdict in ("ERROR", "BLOCK"):
        return "s5", verdict
    return "s0", "无响应"


def bar_cells(counts: dict, total: int) -> str:
    """用 colspan 画条（不用内联 style，CSP 才放行）。"""
    if not total:
        return '<table class="bar"><tr><td class="e" colspan="100"></td></tr></table>'
    order = [("ok", "p"), ("4xx", "w"), ("5xx", "f"), ("na", "e")]
    cells = []
    used = 0
    for key, cls in order:
        n = counts.get(key, 0)
        w = round(n / total * 100)
        if w:
            cells.append(f'<td class="{cls}" colspan="{w}"></td>')
            used += w
    if used < 100:
        cells.append(f'<td class="e" colspan="{100 - used}"></td>')
    return '<table class="bar"><tr>' + "".join(cells) + "</tr></table>"


def bucket_of(case: dict) -> str:
    obs = case.get("obs") or {}
    st = obs.get("status") or (case.get("http") or {}).get("status") or 0
    if 200 <= st < 300:
        return "ok"
    if 400 <= st < 500:
        return "4xx"
    if st >= 500:
        return "5xx"
    return "na"


def render_request(req: dict) -> str:
    if not req:
        return '<div class="tag">本次未记录请求快照</div>'
    rows = [
        ("协议路径", f"{req.get('method') or 'POST'} {req.get('path') or '-'}"),
        ("stream", "是" if req.get("stream") else "否"),
        ("model", req.get("model") or "-"),
        ("messages", f"{req.get('messages')} 条（{'/'.join(req.get('roles') or []) or '-'}）"),
        ("正文字符", req.get("chars")),
    ]
    if req.get("images"):
        rows.append(("图片块", req["images"]))
    if req.get("tools"):
        rows.append(("tools", "、".join(req["tools"])))
    for k, v in (req.get("params") or {}).items():
        rows.append((k, v))
    body = "".join(
        f"<tr><td class='k'>{esc(k)}</td><td>{esc(v)}</td></tr>" for k, v in rows if v not in (None, "")
    )
    return f"<table class='kv'>{body}</table>"


def render_response(case: dict) -> str:
    obs = case.get("obs") or {}
    http = case.get("http") or {}
    if not obs and not http:
        return '<div class="tag">未实测</div>'
    rows = []
    if obs.get("status") or http.get("status"):
        rows.append(("status", obs.get("status") or http.get("status")))
    if http.get("ms"):
        rows.append(("耗时", f"{http['ms']} ms"))
    if obs.get("finish"):
        rows.append(("finish_reason", obs["finish"]))
    for k, v in (obs.get("usage") or {}).items():
        rows.append((f"usage.{k}", v))
    if obs.get("content_len") is not None:
        rows.append(("正文长度", f"{obs.get('content_len')} 字"))
    if obs.get("reasoning_len"):
        rows.append(("推理长度", f"{obs.get('reasoning_len')} 字"))
    if obs.get("tools"):
        rows.append(("tool_calls", "、".join(str(x) for x in obs["tools"])))
    if obs.get("events"):
        rows.append(("流式事件", obs["events"]))
    if obs.get("done") is not None and obs.get("events"):
        rows.append(("[DONE]", "收到" if obs["done"] else "未收到"))
    rid = obs.get("req_id") or http.get("req_id")
    if rid:
        rows.append(("request-id", rid))
    if obs.get("err") or http.get("err"):
        rows.append(("错误", obs.get("err") or http.get("err")))
    kv = "".join(f"<tr><td class='k'>{esc(k)}</td><td>{esc(v)}</td></tr>" for k, v in rows)
    head = ""
    if obs.get("content_head"):
        head = f"<pre>{esc(obs['content_head'])}</pre>"
    elif obs.get("reasoning_head"):
        head = f"<pre>{esc(obs['reasoning_head'])}</pre>"
    elif http.get("brief"):
        head = f"<pre>{esc(http['brief'])}</pre>"
    return (f"<table class='kv'>{kv}</table>{head}")


def render_asserts(case: dict) -> str:
    """只列「观测点 → 官方实得」，不写期望值、不打通过/不通过。"""
    rows = []
    for a in case.get("asserts") or []:
        actual = a.get("actual")
        if actual in (None, ""):
            continue
        text = str(actual)
        if len(text) > 300:
            text = text[:300] + "…"
        rows.append(
            f"<div class='obs-row'><span class='op'>{esc(a.get('op'))}</span>"
            f"<code>{esc(text)}</code></div>"
        )
    if not rows:
        return ""
    return (
        "<div class='obs'><h4>观测记录（官方返回原文）</h4>" + "".join(rows) + "</div>"
    )


def main() -> int:
    ap = argparse.ArgumentParser(description="官方实测记录 → HTML")
    ap.add_argument("receipt")
    ap.add_argument("--catalog", default=str(Path("scripts") / "admission_cases_vendor119.json"))
    ap.add_argument("-o", "--out", default="")
    ap.add_argument("--title", default="")
    args = ap.parse_args()

    src = Path(args.receipt)
    data = json.loads(src.read_text(encoding="utf-8"))
    meta = data.get("meta") or {}
    cat = json.loads(Path(args.catalog).read_text(encoding="utf-8"))
    meta_by_id = {c["id"]: c for c in cat["cases"]}

    model = meta.get("model") or "?"
    base = meta.get("base_url") or ""
    cases = data.get("cases") or []
    title = args.title or f"{model} 官方接口实测记录"

    total_ms = sum(int((c.get("http") or {}).get("ms") or 0) for c in cases)
    buckets = {"ok": 0, "4xx": 0, "5xx": 0, "na": 0}
    for c in cases:
        buckets[bucket_of(c)] += 1
    has_req = any((c.get("obs") or {}).get("req") for c in cases)
    gated = sum(1 for c in cases if c.get("verdict") in ("GATED", "SKIP"))
    calls = sum(1 for c in cases if (c.get("obs") or {}).get("status"))

    out: list[str] = [
        "<!doctype html><html lang='zh-CN'><head><meta charset='utf-8'>",
        f"<title>{esc(title)}</title>",
        '<link rel="stylesheet" href="' + Path(args.out or src.with_suffix('.html')).with_suffix('.css').name + '">',
        "</head><body><div class='wrap'>",
        "<header class='top'>",
        f"<h1>{esc(title)}<span class='sub'>119 项 · 只记录接口真实返回</span></h1>",
        "<div class='meta-chips'>",
        f"<div class='chip'>端点 <b>{esc(base)}</b></div>",
        f"<div class='chip'>模型 <b>{esc(model)}</b></div>",
        f"<div class='chip'>协议 <b>OpenAI Chat / Responses</b></div>",
        f"<div class='chip'>实测 <b>{esc(meta.get('started'))} → {esc(meta.get('finished'))}</b></div>",
        f"<div class='chip'>总量 <b>{len(cases)} 项 / {calls} 次调用</b></div>",
        "</div></header>",
        "<div class='cards'>",
        f"<div class='card blue'><div class='num'>{len(cases)}</div><div class='lbl'>用例总数</div></div>",
        f"<div class='card ok'><div class='num'>{buckets['ok']}</div><div class='lbl'>HTTP 2xx</div></div>",
        f"<div class='card warn'><div class='num'>{buckets['4xx']}</div><div class='lbl'>HTTP 4xx</div></div>",
        f"<div class='card bad'><div class='num'>{buckets['5xx']}</div><div class='lbl'>HTTP 5xx</div></div>",
        f"<div class='card grey'><div class='num'>{gated}</div><div class='lbl'>未实测（未开闸/跳过）</div></div>",
        f"<div class='card'><div class='num'>{total_ms / 1000:.0f}s</div><div class='lbl'>响应累计耗时</div></div>",
        "</div>",
        "<div class='panel'><h3>分组分布</h3>",
    ]

    for g in ORDER:
        gc = [c for c in cases if (meta_by_id.get(c["id"]) or {}).get("group") == g]
        if not gc:
            continue
        counts = {"ok": 0, "4xx": 0, "5xx": 0, "na": 0}
        for c in gc:
            counts[bucket_of(c)] += 1
        label, sub = GROUP_LABEL[g]
        out.append(
            f"<div class='modrow'><div class='modname'><a href='#g-{g}'>{esc(label)}</a>"
            f"<span class='cnt'>{len(gc)} 项</span></div>"
            f"{bar_cells(counts, len(gc))}"
            f"<div class='modstat'><span class='p'>2xx {counts['ok']}</span> · "
            f"<span class='w'>4xx {counts['4xx']}</span> · "
            f"<span class='f'>5xx {counts['5xx']}</span> · "
            f"<span class='e'>未测 {counts['na']}</span></div></div>"
        )
    out.append("</div>")

    for g in ORDER:
        gc = [c for c in cases if (meta_by_id.get(c["id"]) or {}).get("group") == g]
        if not gc:
            continue
        label, sub = GROUP_LABEL[g]
        out.append(f"<h2 class='group' id='g-{g}'>{esc(label)}<span class='gsub'>{esc(sub)} · {len(gc)} 项</span></h2>")
        for c in gc:
            cid = c["id"]
            cm = meta_by_id.get(cid) or {}
            obs = c.get("obs") or {}
            http = c.get("http") or {}
            cls, text = status_bucket(http, c.get("verdict"), obs)
            title_txt = clean_title(cm.get("title") or "", cid)
            ms = http.get("ms")
            tags = [f"<span class='tag'>{g}</span>"]
            if ms:
                tags.append(f"<span class='tag'>{ms} ms</span>")
            if (obs.get("req") or {}).get("stream"):
                tags.append("<span class='tag'>stream</span>")
            if c.get("verdict") in ("GATED", "SKIP"):
                tags.append(f"<span class='tag'>{esc(c.get('verdict'))}</span>")
            out.append(
                f"<div class='case'><div class='case-h'><span class='badge {cls}'>{esc(text)}</span>"
                f"<span class='id'>{esc(cid)}</span><span class='t'>{esc(title_txt)}</span>"
                f"<span class='spacer'></span>{''.join(tags)}</div>"
            )
            if c.get("verdict") in ("GATED", "SKIP") and not obs and not http:
                out.append(f"<div class='note'>{esc(c.get('note') or '本次未执行')}</div></div>")
                continue
            if has_req:
                out.append(
                    "<div class='two'><div class='col'><h4>请求</h4>"
                    + render_request(obs.get("req") or {})
                    + "</div><div class='col'><h4>官方响应</h4>"
                    + render_response(c)
                    + "</div></div>"
                )
            else:
                out.append(
                    "<div class='col'><h4>官方响应</h4>" + render_response(c) + "</div>"
                )
            out.append(render_asserts(c))
            if c.get("note"):
                out.append(f"<div class='note'>{esc(c['note'])}</div>")
            out.append("</div>")

    out.append(
        f"<footer>数据来源 {esc(src.name)} · 由 ci/build_official_report.py 生成 · "
        f"所有字段为接口原样返回的观测值</footer>"
    )
    out.append("</div></body></html>")

    html_path = Path(args.out) if args.out else src.with_suffix(".html")
    css_path = html_path.with_suffix(".css")
    css_path.write_text(CSS.strip() + "\n", encoding="utf-8")
    html_path.write_text("\n".join(out), encoding="utf-8")
    print(f"HTML {html_path} ({html_path.stat().st_size} B, {len(cases)} 项)")
    print(f"CSS  {css_path} ({css_path.stat().st_size} B)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
