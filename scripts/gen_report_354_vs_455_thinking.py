"""354(官方直连) vs 455(smartlai) 思维链对照报告 HTML。

读取 _tasks/ch354_thinking/*.json 与 _tasks/ch455_thinking/*.json，
输出 reports/<YYYY-MM>/channel_354_455_thinking.html（单文件、无外链）。
判定为人工判读 + 数据佐证，判读依据写在每行徽章里。
"""
import json
import html
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

# case, 标题, 协议, (判定等级, 判定说明)
CASES = [
    ("c_plain", "chat 非流式 · thinking 开启（基线）", "chat",
     ("same-ok", "两侧都正常产出 reasoning_content")),
    ("c_plain_s", "chat 流式 · 分片粒度", "chat",
     ("same-ok", "两侧都逐片输出（354 96 片 / 455 87 片），量级一致")),
    ("c_th_off", "chat 非流式 · thinking:disabled", "chat",
     ("diff-bad", "354 关得干净；455 正文仍以「先想：…」开头，把推演写进答案")),
    ("c_effort_none", "chat 非流式 · reasoning_effort:none", "chat",
     ("same-ok", "两侧思考都归零，prompt_tokens 同为 46（上游模板不再注入）")),
    ("c_enable_thinking", "chat 非流式 · enable_thinking:true（不传 thinking）", "chat",
     ("same-ok", "两侧都生效并产出思考；354 因思考过长撞 max_tokens")),
    ("c_json_obj", "chat 非流式 · response_format:json_object + 思考开", "chat",
     ("diff-bad", "354 照常思考（654 字符）；455 思考归零、无 reasoning_content")),
    ("c_json_sch", "chat 非流式 · response_format:json_schema + 思考开", "chat",
     ("diff-bad", "354 照常思考（270 字符）；455 思考归零")),
    ("c_sys_json", "chat 非流式 · 仅 system 要求 JSON（对照）", "chat",
     ("same-ok", "两侧都保留思考 → 抑制源是 response_format 参数，不是「输出 JSON」")),
    ("c_mt16", "chat 非流式 · max_tokens=16 + effort=high", "chat",
     ("same-bad", "两侧都 finish=length、正文 0 字、reasoning_tokens=16 → 预算共享是模型侧行为")),
    ("c_mt256", "chat 非流式 · max_tokens=256 + effort=high", "chat",
     ("same-ok", "354 撞顶无正文、455 已答完；属思考长度差异，非缺陷")),
    ("c_mt1024", "chat 非流式 · max_tokens=1024 + effort=high", "chat",
     ("same-ok", "两侧都 finish=stop")),
    ("c_thoff_thinkprompt", "chat 非流式 · 关思考但 prompt 要求先想", "chat",
     ("diff-bad", "354 正文干净；455 正文出现「先思考：9可由34?不行……」推演")),
    ("c_temp0", "chat 非流式 · temperature=0", "chat",
     ("same-bad", "两侧同为 400 invalid temperature: only 1 is allowed for this model")),
    ("c_tc_specified", "chat 非流式 · tool_choice=指定函数 + 思考开", "chat",
     ("same-bad", "两侧同为 400 tool_choice 'specified' is incompatible with thinking enabled")),
    ("c_tc_required", "chat 非流式 · tool_choice=required + 思考开", "chat",
     ("same-ok", "两侧都保留思考并返回 tool_calls → 不存在「required 静默关思考」")),
    ("m_plain_ns", "messages 非流式 · thinking:enabled", "messages",
     ("same-bad", "两侧 thinking 块都无 signature（上游协议形态）")),
    ("m_plain_s", "messages 流式 · thinking_delta 粒度", "messages",
     ("diff-bad", "354 分 39 片逐字流；455 只有 1 片 156 字符整块吐出")),
    ("r_plain_ns", "responses 非流式 · reasoning.effort=high", "responses",
     ("same-ok", "两侧都把 CoT 放进 reasoning.summary")),
    ("r_plain_s", "responses 流式 · summary.delta 粒度", "responses",
     ("diff-bad", "354 分 56 片；455 只有 2 片 → 整块缓冲")),
]

CHS = ("354", "455")
TITLES = {
    "354": "354 · Moonshot 官方直连<br><span class=muted>api.moonshot.cn</span>",
    "455": "455 · smartlai<br><span class=muted>kimi-k3.1-pro-b</span>",
}
BADGE = {
    "same-ok": ("一致", "#0f7b4f", "#e6f4ee"),
    "same-bad": ("上游固有", "#8a5a00", "#fdf3e0"),
    "diff-bad": ("455 差异", "#a01b1b", "#fdeaea"),
}


def load(ch):
    d = ROOT / "_tasks" / f"ch{ch}_thinking"
    out = {}
    for f in sorted(d.glob("*.json")):
        for r in json.loads(f.read_text(encoding="utf-8")):
            out[r.get("case")] = r
    return out


def esc(v):
    return html.escape("" if v is None else str(v))


def cell(r):
    if not r:
        return '<span class="muted">未执行</span>'
    if r.get("http") != 200:
        return (f'<span class="bad">HTTP {esc(r.get("http"))}</span>'
                f'<div class="err">{esc(r.get("error"))}</div>')
    p = []
    th, txt = r.get("think_chars"), r.get("text_chars")
    if th is not None:
        cls = "ok" if th else "bad"
        p.append(f'思考 <b class="{cls}">{esc(th)}</b> 字符')
    if txt is not None:
        p.append(f"正文 {esc(txt)} 字符")
    if r.get("reasoning_tokens") is not None:
        p.append(f"reasoning_tokens {esc(r['reasoning_tokens'])}")
    if r.get("finish"):
        p.append(f"finish <code>{esc(r['finish'])}</code>")
    if r.get("stop_reason"):
        p.append(f"stop_reason <code>{esc(r['stop_reason'])}</code>")
    if r.get("think_chunks") is not None:
        cls = "bad" if r["think_chunks"] <= 2 else "ok"
        p.append(f'思考分片 <b class="{cls}">{esc(r["think_chunks"])}</b> 片（均 {esc(r["think_avg"])} / 峰 {esc(r["think_max"])}）')
    if r.get("summary_delta_count") is not None:
        cls = "bad" if r["summary_delta_count"] <= 2 else "ok"
        p.append(f'summary delta <b class="{cls}">{esc(r["summary_delta_count"])}</b> 片')
    if r.get("signature_delta_count") is not None:
        p.append(f'signature_delta <b class="bad">{esc(r["signature_delta_count"])}</b> 片')
    if r.get("start_signature_present") is not None:
        p.append(f"content_block_start 的 signature 字段：有（值长 {esc(r.get('start_signature_len'))}）")
    if r.get("thinking_has_signature") is not None:
        v = "有" if r["thinking_has_signature"] else '<b class="bad">无</b>'
        p.append(f"thinking 块 signature：{v}（值长 {esc(r.get('thinking_signature_len'))}）")
    if r.get("block_types"):
        p.append("块类型 <code>" + esc(",".join(r["block_types"])) + "</code>")
    if r.get("msg_keys"):
        p.append("message 键 <code>" + esc(",".join(r["msg_keys"])) + "</code>")
    if r.get("tool_calls"):
        p.append(f"tool_calls {esc(r['tool_calls'])}")
    p.append(f'<span class="muted">{esc(r.get("rt_s"))}s</span>')
    head = r.get("text_head") or ""
    leak = ('<span class="bad">· 命中思考标记</span>' if r.get("text_leak")
            else "")
    quoted = ""
    if head:
        quoted = f'<div class="quote">{esc(head[:88])}</div>'
    return ("<div class=\"kv\">" + "</div><div class=\"kv\">".join(p) + leak + "</div>" + quoted)


def main():
    data = {ch: load(ch) for ch in CHS}
    rows = []
    for case, title, proto, (lvl, why) in CASES:
        label, fg, bg = BADGE[lvl]
        rows.append(f"""<tr>
<td class="case"><div class="ct">{esc(title)}</div>
<div class="muted">{esc(case)} · {esc(proto)}</div>
<div class="vd" style="color:{fg};background:{bg}">{esc(label)}｜{esc(why)}</div></td>
<td>{cell(data['354'].get(case))}</td><td>{cell(data['455'].get(case))}</td></tr>""")

    cnt = {}
    for _, _, _, (lvl, _) in CASES:
        cnt[lvl] = cnt.get(lvl, 0) + 1
    pills = " ".join(
        f'<span class="pill" style="color:{BADGE[k][1]};background:{BADGE[k][2]}">{esc(BADGE[k][0])} {v}</span>'
        for k, v in cnt.items())
    ts = datetime.now().strftime("%Y-%m-%d %H:%M")

    doc = f"""<!doctype html><html lang="zh-CN"><head><meta charset="utf-8">
<title>354 vs 455 思维链对照</title>
<style>
:root{{--bd:#e3e6ea;--mut:#6b7280}}
*{{box-sizing:border-box}}
body{{margin:0;padding:32px 40px 64px;font:14px/1.7 -apple-system,"Segoe UI","Microsoft YaHei",sans-serif;color:#1b1f24;background:#fafbfc}}
h1{{font-size:22px;margin:0 0 6px}}
h2{{font-size:16px;margin:32px 0 12px;padding-bottom:6px;border-bottom:2px solid #1b1f24}}
.meta{{color:var(--mut);font-size:12.5px;margin-bottom:18px}}
.pill{{display:inline-block;padding:3px 10px;border-radius:999px;font-weight:600;margin-right:8px;font-size:12.5px}}
table{{width:100%;border-collapse:collapse;background:#fff;border:1px solid var(--bd);table-layout:fixed}}
th,td{{border-bottom:1px solid var(--bd);padding:11px 13px;vertical-align:top;text-align:left}}
th{{background:#f2f4f7;font-size:12.5px}}
td.case{{width:30%}} .ct{{font-weight:600}}
.kv{{margin:1px 0}}
code{{background:#f0f2f5;padding:1px 5px;border-radius:4px;font-size:12px}}
.muted{{color:var(--mut);font-size:12px}}
.ok{{color:#0f7b4f}} .bad{{color:#a01b1b}}
.err{{margin-top:4px;font-family:ui-monospace,Consolas,monospace;font-size:11.5px;color:#a01b1b;word-break:break-all}}
.quote{{margin-top:6px;padding:6px 9px;background:#f7f8fa;border-left:2px solid #c8cdd4;font-size:12px;color:#3c4450;white-space:pre-wrap;word-break:break-all}}
.vd{{display:inline-block;margin-top:7px;padding:3px 9px;border-radius:4px;font-size:12px;line-height:1.55}}
ul{{margin:8px 0 0 20px;padding:0}} li{{margin:5px 0}}
.card{{background:#fff;border:1px solid var(--bd);padding:14px 18px;margin:12px 0;font-size:13.5px}}
.card.bad{{border-left:3px solid #a01b1b}} .card.warn{{border-left:3px solid #8a5a00}} .card.ok{{border-left:3px solid #0f7b4f}}
.card h3{{margin:0 0 6px;font-size:14px}}
</style></head><body>
<h1>渠道 354（Moonshot 官方直连）× 455（smartlai）思维链对照</h1>
<div class="meta">模型 kimi-k3.1-pro ｜ 网关 https://pinducloud.com.cn ｜ {ts} ｜ 19 用例 × 2 渠道 = 38 请求，每例单次采样</div>
<div>{pills}</div>

<h2>一、结论</h2>
<div class="card bad"><h3>① 455 独有：response_format 会静默关掉思维链</h3>
同一个背包题，354 传 <code>json_object</code> 仍产出 654 字符思考、<code>json_schema</code> 270 字符；455 两者都归零（<code>reasoning_content</code> 键消失、completion_tokens 仅 14/17）。对照组「只在 system 里要求输出 JSON、不传参数」两侧都保留思考，说明问题出在参数本身，不是任务形态。</div>
<div class="card bad"><h3>② 455 独有：messages / responses 流式思维链整块缓冲</h3>
354 <code>/v1/messages</code> 流式把思考拆成 39 片逐字吐（平均 16.5 字符/片，峰值 46）；455 只有 <b>1 片 156 字符</b>。responses 同理：354 分 56 个 summary delta，455 只有 <b>2 片</b>。chat 协议两侧都正常（354 96 片 / 455 87 片），所以退化只发生在需要协议转换的两条路径上。</div>
<div class="card bad"><h3>③ 455 独有：关思考后推演仍写进正文</h3>
<code>thinking:disabled</code> 时 354 正文干净（"存在子集和等于 9，一个子集是 [4, 5]"）；455 正文以「先想：3+4+2=9，这组子集成立。」开头。再叠一句「先思考再回答」的提示词，455 正文直接写「先思考：9可由34?不行……」，354 依然干净。</div>
<div class="card warn"><h3>④ 两侧共有（上游固有，不是网关缺陷）</h3>
<ul>
<li>Anthropic thinking 块<b>没有 signature</b>（非流式连字段都没有，流式 <code>signature:""</code> 且全程 0 个 signature_delta）——两侧一致。</li>
<li><code>tool_choice='specified' + 思考开</code> 两侧同为 400 <code>tool_choice 'specified' is incompatible with thinking enabled</code>，报文一致。</li>
<li><code>temperature=0</code> 两侧同为 400 <code>invalid temperature: only 1 is allowed for this model</code>。</li>
<li><code>max_tokens=16</code> 两侧都 finish=length、正文 0 字、reasoning_tokens=16 —— 思考与正文共享预算。</li>
<li><code>reasoning_effort:none</code> / <code>thinking:disabled</code> 两侧都能正常关掉思考通道。</li>
</ul></div>
<div class="card ok"><h3>⑤ 顺带否掉一个旧怀疑</h3>
<code>tool_choice=required + 思考开</code> 两侧都保留思考并返回 tool_calls（354 583 字符 / 455 318 字符）。此前「required 会静默关思考」是单次采样假象。</div>

<h2>二、逐项对照</h2>
<table><colgroup><col style="width:30%"><col style="width:35%"><col style="width:35%"></colgroup>
<thead><tr><th>用例与判定</th><th>{TITLES['354']}</th><th>{TITLES['455']}</th></tr></thead>
<tbody>{''.join(rows)}</tbody></table>

<h2>三、判读口径</h2>
<div class="card">
<b>455 差异</b>：官方直连正常、455 异常 → 归因 455 上游（smartlai <code>kimi-k3.1-pro-b</code>）或其协议转换路径。<br>
<b>上游固有</b>：两侧表现一致（含同样报错）→ Moonshot 模型/协议本身的形态，与 455、与网关都无关。<br>
<b>一致</b>：两侧都正常。<br>
判定依据是本次单次采样的可观测量：思考字符数与分片数、signature 字段、finish_reason、HTTP 原始报文、正文首段文本，不做统计推断；涉及长度的项已注明属方差而非缺陷。
</div>

<h2>四、方法</h2>
<ul>
<li>同一套 payload 打两个渠道，唯一变量是渠道号（pinned key），模型名、提示词、参数完全一致。</li>
<li>chat：<code>/v1/chat/completions</code>；messages：<code>/v1/messages</code>（thinking.enabled + budget_tokens 2048）；responses：<code>/v1/responses</code>（reasoning.effort=high）。</li>
<li>流式指标由 SSE 逐片统计：思考分片数、平均/峰值字符、首个 thinking_delta 与首个 text_delta 到达时刻。</li>
<li>正文污染检测用标记词正则（<code>&lt;thought&gt;</code>、<code>thinking:</code>、<code>【思考】</code>、<code>先想清楚</code>、<code>内部思考</code>、<code>思考：</code>、<code>思路：</code>），并附正文首段原文供人工复核。</li>
<li>脚本 <code>scripts/probe_354_vs_455_thinking.py</code>；任务单 T-20261123-220017-test-50ca（38 例，256.73s，verify PASS）；原始数据 <code>_tasks/ch354_thinking/</code>、<code>_tasks/ch455_thinking/</code>。</li>
</ul>
</body></html>"""

    out = ROOT / "reports" / datetime.now().strftime("%Y-%m") / "channel_354_455_thinking.html"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(doc, encoding="utf-8")
    print(f"[saved] {out}")
    print("[counts]", cnt)


if __name__ == "__main__":
    main()
