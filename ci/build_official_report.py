"""把 runner 的回执 JSON 渲染成单页报告（版式对齐《模型准出测试报告》skill 出品）。

- 样式走独立 `.css`：Jenkins 归档视图的 CSP 是 `style-src 'self'`，内联 style 会被掐，
  脚本一律不用，所以左侧用例树是静态锚点，右侧详情顺排全部用例。
- 判定口径：契约断言（报告验收标准）决定达标；官方基线只做行为指纹比对，逐项标一致/偏差。
"""
from __future__ import annotations

import argparse
import html
import json
import re
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
GROUP_LABEL = {"P": "性能指标", "C": "契约与错误码", "M": "消息与内容块", "R": "Responses 协议"}
ORDER = ["P", "C", "M", "R"]

VERDICT_LABEL = {
    "PASS": ("通过", "pass"),
    "FAIL": ("未通过", "fail"),
    "BLOCK": ("未通过", "fail"),
    "ERROR": ("未通过", "fail"),
    "GATED": ("跳过", "skip"),
    "REC": ("只记录", "skip"),
    "SKIP": ("跳过", "skip"),
}

BASE_LABEL = {"SAME": ("一致", "base-same"), "DIFF": ("不一致", "base-diff"), "NA": ("不比对", "base-na")}

# 用契约断言（assert_verdict）而不是运行态 verdict 出结论：记基线时 verdict 全被改写成 REC，
# 但 assert_verdict 仍在，基线页据此才能显示「官方是否达标」。
ASSERT_LABEL = {
    "PASS": ("达标", "pass"),
    "FAIL": ("未达标", "fail"),
    "BLOCK": ("未达标", "fail"),
    "ERROR": ("未达标", "fail"),
    "GATED": ("跳过", "skip"),
    "REC": ("只记录", "skip"),
    "SKIP": ("跳过", "skip"),
}


def eff_verdict(case: dict) -> str:
    """页面展示用的判定。

    口径（2026-12-08 用户定）：**以官方实测表现为基线**。
    - `assert_verdict` 优先（已按官方行为改写过的断言）；
    - 基线记录（REC）若全部断言都 ok，就按「通过」算 —— REC 只表示「这条是官方基线记录」，
      不等于「没判定」；
    - 只剩「断言结果未知（ok 为 None，如缓存写入量官方不稳定）」才继续显示「仅记录」。
    """
    v = case.get("assert_verdict") or case.get("verdict") or "SKIP"
    if v == "REC":
        asserts = case.get("asserts") or []
        if asserts and all(a.get("ok") is True for a in asserts):
            return "PASS"
    return v


def case_label(case: dict) -> tuple[str, str]:
    return ASSERT_LABEL.get(eff_verdict(case), ("未实测", "skip"))

CSS = """*{margin:0;padding:0;box-sizing:border-box}
body{font-family:-apple-system,'Segoe UI','Microsoft YaHei',sans-serif;background:#f4f6f9;color:#1f2937;font-size:14px}
.wrap{max-width:1400px;margin:0 auto;padding:16px}
header.top{background:linear-gradient(135deg,#16324f,#1e6bb8);color:#fff;border-radius:10px;padding:22px 26px;box-shadow:0 2px 10px rgba(15,23,42,.18)}
header.top h1{font-size:20px;font-weight:600;display:flex;align-items:center;gap:10px;flex-wrap:wrap}
header.top h1 .sub{font-size:12px;font-weight:400;opacity:.75}
.meta-chips{display:flex;flex-wrap:wrap;gap:8px;margin-top:14px}
.chip{background:rgba(255,255,255,.14);border:1px solid rgba(255,255,255,.22);border-radius:6px;padding:4px 10px;font-size:12px}
.chip b{font-weight:600}
.cards{display:grid;grid-template-columns:repeat(auto-fit,minmax(150px,1fr));gap:12px;margin-top:16px}
.card{background:#fff;border-radius:10px;padding:16px;box-shadow:0 1px 4px rgba(0,0,0,.08);border:1px solid #e5e7eb}
.card .num{font-size:30px;font-weight:700}
.card .lbl{font-size:12px;color:#6b7280;margin-top:2px}
.card.total .num{color:#1e6bb8}.card.pass .num{color:#16a34a}
.card.fail .num{color:#dc2626}.card.skip .num{color:#d97706}.card.rate .num{color:#0f172a}.card.base .num{color:#7c3aed}
.modbars,.failbox{background:#fff;border-radius:10px;padding:16px 18px;margin-top:14px;box-shadow:0 1px 4px rgba(0,0,0,.08);border:1px solid #e5e7eb}
.modbars h3,.failbox h3{font-size:14px;margin-bottom:12px;color:#0f172a}
.modrow{display:grid;grid-template-columns:150px 1fr 260px;gap:10px;align-items:center;padding:7px 0;border-bottom:1px dashed #f0f1f3}
.modrow:last-child{border-bottom:none}
.modname{font-weight:600;font-size:13px}
.modname .cnt{font-weight:400;color:#6b7280;font-size:12px;margin-left:6px}
.bar{height:10px;border-radius:5px;background:#e5e7eb;overflow:hidden;display:flex}
.bar .seg{height:100%}
.bar .p{background:#22c55e}.bar .f{background:#ef4444}.bar .s{background:#f59e0b}
.modstat{font-size:12px;color:#4b5563;text-align:right}
.failbox li{list-style:none;padding:6px 0;border-bottom:1px dashed #f0f1f3;font-size:13px}
.failbox li a{color:#dc2626;font-weight:600;text-decoration:none}
.failbox li span{color:#6b7280}
.main{display:grid;grid-template-columns:300px 1fr;gap:14px;margin-top:16px;align-items:start}
aside.tree{background:#fff;border-radius:10px;box-shadow:0 1px 4px rgba(0,0,0,.08);border:1px solid #e5e7eb;position:sticky;top:12px;max-height:calc(100vh - 24px);overflow:auto}
.tools{padding:10px 12px;border-bottom:1px solid #e5e7eb}
.tools .hint{font-size:11.5px;color:#94a3b8}
.mod{border-bottom:1px solid #f0f1f3}
.mod-h{padding:9px 12px;font-weight:600;font-size:13px;display:flex;justify-content:space-between;align-items:center}
.mod-h .mstat{font-size:11px;font-weight:400}
.mstat .p{color:#16a34a}.mstat .f{color:#dc2626}.mstat .s{color:#d97706}
.case-list{display:block}
.case-item{padding:5px 12px 5px 18px;font-size:12.5px;display:flex;gap:8px;align-items:center;border-left:3px solid transparent;text-decoration:none;color:inherit}
.case-item:hover{background:#eff6fc;border-left-color:#93c5fd}
.dot{width:8px;height:8px;border-radius:50%;flex:none}
.dot.pass{background:#22c55e}.dot.fail{background:#ef4444}.dot.skip{background:#f59e0b}
.case-item .no{font-weight:600;color:#374151;white-space:nowrap}
.case-item .nm{overflow:hidden;text-overflow:ellipsis;white-space:nowrap;color:#4b5563}
.detail-col{display:flex;flex-direction:column;gap:14px}
article.detail{background:#fff;border-radius:10px;box-shadow:0 1px 4px rgba(0,0,0,.08);border:1px solid #e5e7eb;padding:18px 22px;scroll-margin-top:12px}
.case-head{display:flex;align-items:center;gap:10px;flex-wrap:wrap;padding-bottom:12px;border-bottom:1px solid #e5e7eb}
.case-head h2{font-size:16px}
.badge{font-size:12px;font-weight:700;border-radius:5px;padding:3px 10px;color:#fff}
.badge.pass{background:#16a34a}.badge.fail{background:#dc2626}.badge.skip{background:#d97706}
.tag{background:#eef2f7;border-radius:4px;padding:3px 8px;font-size:12px;color:#374151}
.tag.base-same{background:#dcfce7;color:#166534}.tag.base-diff{background:#fee2e2;color:#991b1b}.tag.base-na{background:#f1f5f9;color:#64748b}
.sec{margin-top:16px}
.sec>h3{font-size:13.5px;color:#0f172a;border-left:4px solid #1e6bb8;padding-left:8px;margin-bottom:9px}
pre.assert{background:#f8fafc;border:1px solid #e5e7eb;border-radius:8px;padding:12px;font-family:Consolas,'Courier New',monospace;font-size:12.5px;white-space:pre-wrap;word-break:break-all;line-height:1.55}
.http-card{border:1px solid #e5e7eb;border-radius:9px;margin-bottom:12px;overflow:hidden}
.http-h{background:#f1f5f9;padding:9px 12px;font-size:12.5px;display:flex;gap:8px;align-items:center;flex-wrap:wrap}
.http-h .m{font-weight:700;color:#1e6bb8}
.http-h .u{color:#475569;word-break:break-all;font-family:Consolas,monospace}
.st{font-weight:700;border-radius:4px;padding:1px 7px;color:#fff;font-size:12px}
.st.s2{background:#16a34a}.st.s4{background:#d97706}.st.s5{background:#dc2626}.st.s0{background:#64748b}
.http-h .nt{color:#94a3b8;font-size:11.5px}
.http-cols{display:grid;grid-template-columns:1fr 1fr;gap:0}
.hcol{padding:10px 12px}
.hcol.req{border-right:1px solid #e5e7eb;background:#fcfdff}
.hcol h4{font-size:12px;color:#64748b;margin-bottom:7px}
table.kv{width:100%;border-collapse:collapse;margin-bottom:8px}
table.kv td{border:1px solid #eef0f3;padding:3px 7px;font-size:11.5px;word-break:break-all;vertical-align:top}
table.kv td.k{width:38%;color:#475569;background:#f8fafc}
table.kv tr.rid td{background:#fefce8;font-weight:600}
pre.body{background:#0f172a;color:#e2e8f0;border-radius:7px;padding:10px;font-family:Consolas,monospace;font-size:11.5px;white-space:pre-wrap;word-break:break-all;max-height:360px;overflow:auto;line-height:1.5}
.extra-text{background:#f8fafc;border:1px solid #e5e7eb;border-radius:8px;padding:10px 12px;font-size:12.5px;color:#374151;line-height:1.6}
.extra-text code{font-family:Consolas,monospace;background:#eef2f7;border-radius:3px;padding:0 4px}
.base-note{border-left:4px solid #1e6bb8;padding:8px 12px;background:#f8fafc;border-radius:6px;font-size:12.5px;color:#374151}
.base-note.diff{border-left-color:#dc2626;background:#fef7f7}
.base-note.same{border-left-color:#16a34a;background:#f6fdf8}
.base-note.na{border-left-color:#94a3b8;background:#f8fafc;color:#64748b}
table.data{border-collapse:collapse;margin-top:10px;width:100%}
table.data th{background:#f1f5f9;border:1px solid #e5e7eb;padding:6px 10px;font-size:12px;text-align:left}
table.data td{border:1px solid #e5e7eb;padding:5px 10px;font-size:12px;word-break:break-all}
.empty{color:#94a3b8;padding:40px;text-align:center}
footer{color:#94a3b8;font-size:12px;text-align:center;padding:18px}
@media (max-width:900px){.main{grid-template-columns:1fr}aside.tree{position:static;max-height:340px}.http-cols{grid-template-columns:1fr}.hcol.req{border-right:none;border-bottom:1px solid #e5e7eb}}
"""

JUNK_TAIL = re.compile(r"(验证|检查|确认|确保|并核|并检|以验证|以确认|，且|, and)\s*$")
SCENE = re.compile(r"\s*(要求|期望|应|必须|需)[^。]{0,40}$")
TITLE_FIX = {
    "C-032": "SSE 传输结束",
    "C-038": "总 Token 用量",
    "C-084": "system 注入工具",
    "R-005": "响应 Token 用量",
}
_esc = html.escape


def esc(v) -> str:
    return _esc("" if v is None else str(v), quote=True)


def norm_ws(s: str) -> str:
    return re.sub(r"\s+", " ", (s or "").strip())


def clean_title(t: str, cid: str) -> str:
    if cid in TITLE_FIX:
        return TITLE_FIX[cid]
    s = norm_ws(t)
    # 目录里的 title 是「标题 +。+ 场景句」，只留标题段
    s = s.split("。")[0]
    s = s.replace("top_logprob s", "top_logprobs").replace("safety_ident ifier", "safety_identifier")
    s = s.replace("视觉输入·", "").replace("工具·", "").replace("缓存·", "")
    s = SCENE.sub("", s).rstrip("，,、 。")
    return s or cid


def status_bucket(code) -> tuple[str, str]:
    if code in (None, "", 0):
        return "s0", "s0"
    try:
        n = int(code)
    except (TypeError, ValueError):
        return "s0", "s0"
    if n == 0:
        return "s0", "s0"
    if 200 <= n < 300:
        return "s2", "s2"
    if 400 <= n < 500:
        return "s4", "s4"
    if n >= 500:
        return "s5", "s5"
    return "s0", "s0"


def kv_rows(pairs) -> str:
    return "".join(
        f"<tr><td class='k'>{esc(k)}</td><td>{esc(v)}</td></tr>"
        for k, v in pairs if v not in (None, "", {}, [])
    )


def render_request(case: dict) -> str:
    req = (case.get("obs") or {}).get("req") or {}
    if not req:
        why = case.get("note") or "本次没有发出请求（被成本闸门拦住或人工跳过）。"
        return f"<div class='extra-text'>{esc(why)}</div>"
    pairs = [
        ("方法 / 路径", f"{req.get('method', 'POST')} {req.get('path', '')}"),
        ("流式", "是" if req.get("stream") else "否"),
        ("model", req.get("model")),
        ("messages", f"{req.get('messages', 0)} 条" + (f"（{'/'.join(req.get('roles') or [])}）"
                                                     if req.get("roles") else "")),
        ("tools", "、".join(req.get("tools") or [])),
        ("正文字符", req.get("chars")),
        ("图片", req.get("images") or 0),
        ("其它参数", json.dumps(req.get("params") or {}, ensure_ascii=False) if req.get("params") else ""),
        ("顶层字段", "、".join(req.get("keys") or [])),
    ]
    body = req.get("body") or ""
    out = f"<table class='kv'>{kv_rows(pairs)}</table>"
    if body:
        out += f"<pre class='body'>{esc(body)}</pre>"
    return out


def render_response(case: dict) -> str:
    obs = case.get("obs") or {}
    http = case.get("http") or {}
    if not obs:
        return "<div class='extra-text'>本次没有拿到响应。</div>"
    usage = obs.get("usage") or {}
    pairs = [
        ("status", obs.get("status")),
        ("finish_reason", obs.get("finish")),
        ("正文长度", f"{obs.get('content_len') or 0} 字"),
        ("推理长度", f"{obs.get('reasoning_len') or 0} 字"),
        ("工具调用", len(obs.get("tools") or [])),
        ("SSE 事件", obs.get("events") or 0),
        ("收到 [DONE]", "是" if obs.get("done") else "否"),
        ("prompt_tokens", usage.get("prompt_tokens")),
        ("completion_tokens", usage.get("completion_tokens")),
        ("total_tokens", usage.get("total_tokens")),
        ("cached_tokens", (usage.get("prompt_tokens_details") or {}).get("cached_tokens")),
        ("request-id", obs.get("req_id") or http.get("req_id")),
        ("异常", obs.get("err")),
    ]
    body = http.get("body") or ""
    out = f"<table class='kv'>{kv_rows(pairs)}</table>"
    if body:
        out += f"<pre class='body'>{esc(body)}</pre>"
    return out


def render_asserts(case: dict) -> str:
    rows = case.get("asserts") or []
    if not rows:
        note = case.get("note") or "本项没有断言（只记录观测）。"
        return f"<div class='extra-text'>{esc(note)}</div>"
    lines = []
    for a in rows:
        mark = {"True": "✓", "False": "✗", "None": "·"}.get(str(a.get("ok")), "·")
        op = a.get("op")
        if a.get("ok") is None:
            tag = f"（{a.get('ok_text')}）" if a.get("ok_text") else ""
            lines.append(f"{mark} {op:<20s} {a.get('actual')}{tag}")
        else:
            lines.append(f"{mark} {op:<20s} 期望 {a.get('expect')}  实得 {a.get('actual')}")
    return f"<pre class='assert'>{esc(chr(10).join(lines))}</pre>"


def render_report_sec(case: dict) -> str:
    """实测是否与《测试验收报告》的验收标准一致——基线页和渠道页都带这一栏。"""
    rv = case.get("report_verdict")
    ev = eff_verdict(case)
    if rv in (None, "", "不适用") or ev not in ("PASS", "FAIL", "BLOCK", "ERROR"):
        return ""
    mine = "达标" if ev == "PASS" else "未达标"
    same = rv == mine
    cls = "same" if same else "diff"
    tail = ("一致。" if same else
            "不一致 —— 以本次官方实测为准；报告口径判得过严或描述有误，已在基线中按官方行为修正。")
    return (f"<div class='sec'><h3>与报告口径对照（以官方实测为准）</h3>"
            f"<div class='base-note {cls}'>报告口径：<b>{esc(rv)}</b>；本次官方实测：<b>{esc(mine)}</b> —— {tail}</div>"
            f"</div>")


def render_baseline(case: dict, ref_name: str) -> str:
    bl = case.get("baseline")
    if not bl:
        return ""
    verdict = bl.get("verdict", "NA")
    if verdict == "SAME":
        return ("<div class='base-note same'>与官方基线 <b>" + esc(ref_name) +
                "</b> 一致：状态码、结束原因、工具调用、内容量级、各断言真假均相同。</div>")
    if verdict == "DIFF":
        rows = "".join(
            f"<tr><td>{esc(d.get('field'))}</td><td>{esc(d.get('baseline'))}</td>"
            f"<td><b>{esc(d.get('actual'))}</b></td></tr>"
            for d in bl.get("diffs") or []
        )
        return ("<div class='base-note diff'>与官方基线 <b>" + esc(ref_name) +
                "</b> 不一致，差异字段 " + str(len(bl.get("diffs") or [])) + " 个：</div>"
                "<table class='data'><tr><th>字段</th><th>官方基线</th><th>本次实测</th></tr>"
                + rows + "</table>")
    return ("<div class='base-note na'>未与基线比对：" + esc(bl.get("note") or "基线没有这一项") + "。</div>")


def bar_segments(stat: dict, total: int) -> tuple[str, set[int]]:
    """返回 (html, 用到的百分比集合)；宽度用外部 css 的 .wN 类，避免内联 style 被 CSP 掐。"""
    widths: set[int] = set()
    parts = []
    for key, cls in (("pass", "p"), ("fail", "f"), ("skip", "s")):
        n = stat.get(key, 0)
        if not n or not total:
            continue
        w = max(1, round(n * 100 / total))
        if w >= 100:
            w = 99
        widths.add(w)
        parts.append(f"<div class='seg {cls} w{w}'></div>")
    return "".join(parts), widths


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="把验收回执渲染成单页报告")
    ap.add_argument("receipt")
    ap.add_argument("--catalog", default=str(HERE.parent / "scripts" / "admission_cases_vendor119.json"))
    ap.add_argument("-o", "--out", default="")
    ap.add_argument("--title", default="")
    ap.add_argument("--css", default="")
    args = ap.parse_args(argv)

    rc = json.loads(Path(args.receipt).read_text(encoding="utf-8"))
    cat_path = Path(args.catalog)
    catalog = {}
    if cat_path.exists():
        catalog = {c["id"]: c for c in json.loads(cat_path.read_text(encoding="utf-8"))["cases"]}

    meta = rc.get("meta") or {}
    cases = rc.get("cases") or []
    counts = rc.get("counts") or {}
    bref = rc.get("baseline_ref") or {}
    ref_name = bref.get("name") or ""

    total = len(cases)
    effs = [eff_verdict(c) for c in cases]
    n_pass = sum(1 for v in effs if v == "PASS")
    n_fail = sum(1 for v in effs if v in ("FAIL", "BLOCK", "ERROR"))
    n_skip = total - n_pass - n_fail
    judged = n_pass + n_fail
    rate = f"{round(n_pass * 100 / judged)}%" if judged else "-"
    n_diff = bref.get("diff")
    # 与报告验收标准的一致性：报告说达标、本次却未达标（或反之）都要显式计数，
    # 否则页面上"通过率 99%"会和报告里的"7 项未达标"打架。
    rep_map = {"PASS": "达标", "FAIL": "未达标", "SKIP": "不适用",
               "GATED": "受阻", "BLOCK": "受阻", "ERROR": "受阻", "REC": "基线"}
    rep_pairs = [(c.get("report_verdict"), eff_verdict(c)) for c in cases
                 if c.get("report_verdict") and eff_verdict(c) != "REC"]   # 基线记录不算判定
    n_agree = sum(1 for rep, eff in rep_pairs if rep == rep_map.get(eff, eff))
    agree_num = f"{n_agree}/{len(rep_pairs)}" if rep_pairs else "-"

    title = args.title or "金总测试脚本 · 接口实测记录"
    out_path = Path(args.out) if args.out else Path(args.receipt).with_suffix(".html")
    css_name = Path(args.css).name if args.css else out_path.with_suffix(".css").name

    # 分组统计
    groups: dict[str, dict] = {}
    for c in cases:
        gid = (c["id"] or "?")[0]
        g = groups.setdefault(gid, {"pass": 0, "fail": 0, "skip": 0, "ids": []})
        v = eff_verdict(c)
        g["ids"].append(c["id"])
        if v == "PASS":
            g["pass"] += 1
        elif v in ("FAIL", "BLOCK", "ERROR"):
            g["fail"] += 1
        else:
            g["skip"] += 1

    widths: set[int] = set()
    mod_rows = []
    for gid in [g for g in ORDER if g in groups] + sorted(set(groups) - set(ORDER)):
        g = groups[gid]
        n = len(g["ids"])
        segs, ws = bar_segments(g, n)
        widths |= ws
        modstat = (f"<span class='p'>通过 {g['pass']}</span> · "
                   f"<span class='f'>未通过 {g['fail']}</span> · "
                   f"<span class='s'>跳过 {g['skip']}</span>")
        mod_rows.append(
            f"<div class='modrow'><div class='modname'>{esc(GROUP_LABEL.get(gid, gid))}"
            f"<span class='cnt'>{n} 项</span></div>"
            f"<a class='bar' href='#g-{esc(gid)}'>{segs}</a>"
            f"<div class='modstat'>{modstat}</div></div>"
        )

    fails = [c for c in cases if eff_verdict(c) in ("FAIL", "BLOCK", "ERROR")]
    fail_items = "".join(
        f"<li><a href='#case-{esc(c['id'])}'>{esc(c['id'])} {esc(clean_title((catalog.get(c['id']) or {}).get('title', c.get('note', '')), c['id']))}</a>"
        f" <span>· {esc(case_label(c)[0])}"
        f"{(' · 基线不一致') if (c.get('baseline') or {}).get('verdict') == 'DIFF' else ''}</span></li>"
        for c in fails
    ) or "<li><span>本次没有未通过用例</span></li>"

    tree = []
    for gid in [g for g in ORDER if g in groups] + sorted(set(groups) - set(ORDER)):
        g = groups[gid]
        items = []
        for cid in g["ids"]:
            c = next(x for x in cases if x["id"] == cid)
            label, cls = case_label(c)
            ttl = clean_title((catalog.get(cid) or {}).get("title", c.get("note", "")), cid)
            items.append(
                f"<a class='case-item' href='#case-{esc(cid)}'><span class='dot {cls}'></span>"
                f"<span class='no'>{esc(cid)}</span><span class='nm'>{esc(ttl)}</span></a>"
            )
        tree.append(
            f"<div class='mod' id='g-{esc(gid)}'><div class='mod-h'>{esc(GROUP_LABEL.get(gid, gid))}"
            f"<span class='mstat'><span class='p'>{g['pass']}</span>/"
            f"<span class='f'>{g['fail']}</span>/<span class='s'>{g['skip']}</span></span></div>"
            f"<div class='case-list'>{''.join(items)}</div></div>"
        )

    cards = [
        ("total", total, "用例总数"),
        ("pass", n_pass, "通过"),
        ("fail", n_fail, "未通过"),
        ("skip", n_skip, "跳过 / 未实测"),
        ("rate", rate, "本次实测通过率"),
        ("agree", agree_num, "与报告口径一致（参考）"),
        ("base", n_diff if n_diff is not None else "-", "与官方基线偏差"),
    ]
    card_html = "".join(
        f"<div class='card {cls}'><div class='num'>{esc(num)}</div><div class='lbl'>{esc(lbl)}</div></div>"
        for cls, num, lbl in cards
    )

    chips = [
        ("端点", meta.get("base_url")),
        ("模型", meta.get("model")),
        ("判定口径", "契约断言判达标；官方基线只比对行为指纹"),
        ("比对基线", ref_name or "未比对"),
        ("报告时间", time.strftime("%Y-%m-%d %H:%M")),
        ("用例清单", meta.get("catalog")),
        ("请求次数", meta.get("requests")),
        ("耗时", f"{meta.get('elapsed_s')} s"),
    ]
    chip_html = "".join(f"<span class='chip'>{esc(k)}: <b>{esc(v)}</b></span>"
                        for k, v in chips if v not in (None, ""))

    detail = []
    for c in cases:
        cid = c["id"]
        label, vcls = case_label(c)
        ttl = clean_title((catalog.get(cid) or {}).get("title", c.get("note", "")), cid)
        gid = cid[0]
        bl = (c.get("baseline") or {}).get("verdict")
        bl_tag = ""
        if bl:
            bl_label, bl_cls = BASE_LABEL.get(bl, ("不比对", "base-na"))
            bl_tag = f"<span class='tag {bl_cls}'>基线{esc(bl_label)}</span>"
        code = (c.get("http") or {}).get("status")
        _, st_cls = status_bucket(code)
        ms = (c.get("http") or {}).get("ms")
        stream = "流式" if ((c.get("obs") or {}).get("req") or {}).get("stream") else "非流式"
        detail.append(
            f"<article class='detail' id='case-{esc(cid)}'>"
            f"<div class='case-head'><span class='badge {vcls}'>{esc(label)}</span>"
            f"<h2>{esc(cid)} {esc(ttl)}</h2>"
            f"<span class='tag'>{esc(GROUP_LABEL.get(gid, gid))}</span>{bl_tag}"
            f"<span class='tag'>{esc(ms)} ms</span><span class='tag'>{esc(stream)}</span></div>"
            f"<div class='sec'><h3>断言判断</h3>{render_asserts(c)}</div>"
            f"{render_report_sec(c)}"
            f"<div class='sec'><h3>请求数据 / 响应数据</h3>"
            f"<div class='http-card'><div class='http-h'>"
            f"<span class='m'>{(c.get('obs') or {}).get('req', {}).get('method', 'POST')}</span>"
            f"<span class='u'>{esc((c.get('obs') or {}).get('req', {}).get('path', ''))}</span>"
            f"<span class='st {st_cls}'>{esc(code)}</span>"
            f"<span class='nt'>{esc(ms)} ms · {esc(stream)}</span></div>"
            f"<div class='http-cols'>"
            f"<div class='hcol req'><h4>请求数据</h4>{render_request(c)}</div>"
            f"<div class='hcol'><h4>响应数据</h4>{render_response(c)}</div>"
            f"</div></div></div>"
            + (f"<div class='sec'><h3>官方基线对照</h3>{render_baseline(c, ref_name)}</div>" if bl else "")
            + "</article>"
        )

    css = CSS + "".join(f".bar .w{w}{{flex:0 0 {w}%}}" for w in sorted(widths))
    css_path = out_path.with_suffix(".css")
    css_path.write_text(css, encoding="utf-8")

    page = f"""<!DOCTYPE html>
<html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{esc(title)}</title>
<link rel="stylesheet" href="{esc(css_name)}">
</head><body><div class="wrap">
<header class="top"><h1>{esc(title)} <span class="sub">单文件报告 · 请求数据 / 响应数据 / 断言判断 / 官方基线对照</span></h1>
<div class="meta-chips">{chip_html}</div></header>
<div class="cards">{card_html}</div>
<div class="modbars"><h3>模块统计</h3>{''.join(mod_rows)}</div>
<div class="failbox"><h3>未通过用例速览</h3><ul>{fail_items}</ul></div>
<div class="main">
<aside class="tree"><div class="tools"><div class="hint">用例清单（点编号跳到详情）</div></div>{''.join(tree)}</aside>
<div class="detail-col">{''.join(detail)}</div>
</div>
<footer>由 119 项验收脚本生成 · 回执 {esc(Path(args.receipt).name)} · 生成时间 {time.strftime('%Y-%m-%d %H:%M:%S')}</footer>
</div></body></html>
"""
    out_path.write_text(page, encoding="utf-8")
    print(f"HTML {out_path} ({len(page.encode('utf-8'))} B, {total} 项)")
    print(f"CSS  {css_path} ({len(css.encode('utf-8'))} B)")
    if n_diff is not None:
        print(f"基线 {ref_name}：一致 {bref.get('same')} / 偏差 {bref.get('diff')} / 不比对 {bref.get('na')}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
