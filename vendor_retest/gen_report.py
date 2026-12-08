#!/usr/bin/env python3
# -*- coding: utf-8 -*-
r"""把 vendor_retest 的两份结果 JSON 渲染成一份 HTML 报告。

用法：
    python vendor_retest/gen_report.py \
        --glm _tasks/vendor_retest/382_glm-5.3_v2.json \
        --ds  _tasks/vendor_retest/469_ds_v2.json \
        --out reports/2026-11/channel_382_469_vendor_retest.html

只读取结果 JSON，不发任何请求。
"""
from __future__ import annotations

import argparse
import html
import json
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional


# --------------------------------------------------------------------------- #
# 数据装载
# --------------------------------------------------------------------------- #
def load(path: str) -> Dict[str, Any]:
    with open(path, "r", encoding="utf-8") as handle:
        return json.load(handle)


def index(data: Dict[str, Any]) -> Dict[str, Dict[str, Any]]:
    return {row["id"]: row for row in data["results"]}


def esc(value: Any) -> str:
    return html.escape("" if value is None else str(value))


def verdict_class(verdict: str) -> str:
    return {"PASS": "pass", "FAIL": "fail", "OBSERVE": "obs"}.get(verdict, "obs")


# --------------------------------------------------------------------------- #
# 缺陷台账：一行一个用例，两个渠道并排
# --------------------------------------------------------------------------- #
GROUPS = [
    ("anth_tooluse", "Anthropic 工具调用 tool_use 块", "deepseek §3.1"),
    ("cache_type", "缓存类型识别与命中记账", "deepseek §4.1"),
    ("resp_chain", "Responses previous_response_id 多轮", "deepseek §4.1"),
    ("websearch", "联网搜索引用有效性", "deepseek §5 / glm §5.1"),
    ("reason_budget", "推理内容挤占输出预算", "glm §3"),
    ("think_switch", "思考开关实效", "glm §4"),
]


def rows_of(data: Dict[str, Any], group: str) -> List[Dict[str, Any]]:
    return [row for row in data["results"] if row["group"] == group]


def card_case(row: Optional[Dict[str, Any]], label: str) -> str:
    if not row:
        return '<div class="cc"><div class="cch">%s</div><div class="ccb muted">无数据</div></div>' % esc(label)
    evidence = row.get("evidence") or {}
    brief = []
    for key in ("content_cjk", "finish", "reasoning_tokens", "tool_name", "stop_reason"):
        if key in evidence and evidence[key] is not None:
            brief.append("%s=%s" % (key, evidence[key]))
    if not brief:
        cache = evidence.get("cache") or {}
        if cache:
            brief.append("cache read=%s write=%s" % (cache.get("read"), cache.get("write")))
    return (
        '<div class="cc"><div class="cch">%s · HTTP %s · %.2fs</div>'
        '<div class="ccv %s">%s</div>'
        '<div class="ccb">%s</div>'
        '<div class="ccb muted">%s</div></div>'
    ) % (
        esc(label), esc(row.get("status")), row.get("elapsed") or 0,
        verdict_class(row.get("verdict")), esc(row.get("verdict")),
        esc(row.get("reason")), esc(" · ".join(brief)),
    )


def build_group_table(glm: Dict[str, Any], ds: Dict[str, Any],
                      group: str) -> str:
    grows = {r["id"]: r for r in rows_of(glm, group)}
    drows = {r["id"]: r for r in rows_of(ds, group)}
    ids = sorted(set(grows) | set(drows))
    out = ['<table class="grid"><thead><tr>'
           '<th style="width:6%">ID</th><th style="width:26%">用例</th>'
           '<th style="width:11%">382 glm-5.3</th><th style="width:35%">判定依据（382）</th>'
           '<th style="width:11%">469 deepseek</th><th style="width:11%">判定依据（469）</th>'
           '</tr></thead><tbody>']
    for cid in ids:
        g = grows.get(cid)
        d = drows.get(cid)
        title = (g or d)["title"]
        out.append(
            '<tr><td class="cid">%s</td><td>%s</td>'
            '<td class="v %s">%s<div class="http">HTTP %s</div></td>'
            '<td class="why">%s</td>'
            '<td class="v %s">%s<div class="http">HTTP %s</div></td>'
            '<td class="why">%s</td></tr>'
            % (
                esc(cid), esc(title),
                verdict_class((g or {}).get("verdict", "")), esc((g or {}).get("verdict", "")),
                esc((g or {}).get("status")), esc((g or {}).get("reason", "")),
                verdict_class((d or {}).get("verdict", "")), esc((d or {}).get("verdict", "")),
                esc((d or {}).get("status")), esc((d or {}).get("reason", "")),
            )
        )
    out.append("</tbody></table>")
    return "".join(out)


def count_verdicts(data: Dict[str, Any]) -> Dict[str, int]:
    tally = {"PASS": 0, "FAIL": 0, "OBSERVE": 0}
    for row in data["results"]:
        tally[row["verdict"]] = tally.get(row["verdict"], 0) + 1
    return tally


# --------------------------------------------------------------------------- #
# 结论文字（人工撰写，随数据更新）
# --------------------------------------------------------------------------- #
def conclusion_rows() -> List[Dict[str, str]]:
    return [
        {
            "item": "Anthropic /v1/messages 工具调用",
            "doc": "deepseek §3.1 报「只返回 text 块、stop_reason=end_turn，无 tool_use」",
            "glm": "已修复",
            "ds": "已修复",
            "detail": "两侧三臂全部返回 tool_use 块，input 结构正确（location=北京、unit=c），"
                      "stop_reason=tool_use。带 tool_choice 强制的 A2/A3 也通过，说明不是模型偶然配合。",
            "level": "pass",
        },
        {
            "item": "chat 长前缀缓存命中记账",
            "doc": "deepseek §4.1 报「4035 prompt_tokens 下 cached_tokens=0」",
            "glm": "已修复",
            "ds": "已修复",
            "detail": "C2 两侧均报 cached_tokens=3712；换前缀的 C3 均为 0，证明命中是真实统计而非固定回填。",
            "level": "pass",
        },
        {
            "item": "messages 显式 cache_control",
            "doc": "deepseek §4.1 间接项",
            "glm": "通过",
            "ds": "通过",
            "detail": "C4/C5 用与 chat 臂隔离的独立前缀，首请 read=0、二请 read=3712，"
                      "确认 cache_control:ephemeral 断点被真实识别，不是读到 chat 预热的缓存。",
            "level": "pass",
        },
        {
            "item": "Responses previous_response_id 多轮",
            "doc": "deepseek §4.1 报 HTTP 400 InvalidParameter.PreviousResponseNotFound",
            "glm": "未修复",
            "ds": "未修复",
            "detail": "两侧第二轮均被拒。但错误文案已变：由「找不到该 response」变成"
                      "「不支持有状态续接，请重发完整 input」（glm: invalid_request_error / ds: 400002）。"
                      "这是能力声明，不是查表失败——按当前实现，该参数永远不可能生效。",
            "level": "fail",
        },
        {
            "item": "联网搜索引用有效性",
            "doc": "deepseek §5 报编造链接；glm §5.1 报明文「无法联网」",
            "glm": "未修复",
            "ds": "未修复",
            "detail": "web_search_options 在两侧均未被消费：W1/W2 均命中「无法联网/无法实时」话术，"
                      "annotations 为空，web_search 字段为 null。glm 的 W2 仍在正文给出 36kr / huxiu / "
                      "theverge 等站点链接，但这些不是检索结果。",
            "level": "fail",
        },
        {
            "item": "chat 推理挤占输出预算",
            "doc": "glm §3 报 max_completion_tokens=512 时 content 为空、reasoning_tokens=511",
            "glm": "已修复（512 档）",
            "ds": "仍存在（64 档）",
            "detail": "glm 的 64 / 512 / 4096 三档正文均为 18–22 汉字，文档所述 512 档已正常。"
                      "ds 在 64 档正文为空、finish_reason=length、reasoning_tokens 吃满 64；"
                      "512/4096 档正常，属预算分配边界问题。",
            "level": "warn",
        },
        {
            "item": "Responses max_output_tokens 挤占",
            "doc": "glm §3.2 报 max_output_tokens=64 时 content=[]、incomplete_details.reason=max_output_tokens",
            "glm": "未修复",
            "ds": "不受影响",
            "detail": "glm 的 B4 仍返回正文为空、finish=max_output_tokens、reasoning_tokens=64；"
                      "ds 同请求返回 ok，正文正常。",
            "level": "fail",
        },
        {
            "item": "思考开关实效",
            "doc": "glm §4 报 reasoning_effort=minimal 时 reasoning_tokens=0，实效「未验证」",
            "glm": "档位集不同",
            "ds": "档位梯度不明显",
            "detail": "glm 拒绝 minimal（HTTP 400：仅支持 low/high/max），文档的 minimal 实验在当前渠道"
                      "不可复现。补齐 low/high/无参三档后：low≈1、high≈1、无参≈408/330/364（三轮）。"
                      "即 glm 的显式 low/high 反而几乎不产生 reasoning，只有不传时才思考。"
                      "ds 四档 reasoning_tokens 在 50–93 间波动，无单调梯度。",
            "level": "warn",
        },
    ]


def build_conclusion_table() -> str:
    out = ['<table class="grid"><thead><tr>'
           '<th style="width:18%">差异项</th><th style="width:20%">文档原始断言</th>'
           '<th style="width:9%">382 glm-5.3</th><th style="width:11%">469 deepseek</th>'
           '<th style="width:42%">本次复测结论</th></tr></thead><tbody>']
    for row in conclusion_rows():
        out.append(
            '<tr><td><strong>%s</strong></td><td class="muted">%s</td>'
            '<td class="v %s">%s</td><td class="v %s">%s</td><td class="why">%s</td></tr>'
            % (esc(row["item"]), esc(row["doc"]),
               row["level"], esc(row["glm"]), row["level"], esc(row["ds"]),
               esc(row["detail"]))
        )
    out.append("</tbody></table>")
    return "".join(out)


CSS = """
:root{--bg:#0f1115;--panel:#171a21;--line:#262b36;--fg:#e6e9ef;--muted:#8b93a5;
--pass:#2ea043;--fail:#d9453d;--warn:#d29922;--obs:#316dca;}
*{box-sizing:border-box}
body{margin:0;background:var(--bg);color:var(--fg);
font:14px/1.65 -apple-system,"Segoe UI","Microsoft YaHei",sans-serif}
.wrap{max-width:1420px;margin:0 auto;padding:36px 28px 72px}
h1{font-size:25px;margin:0 0 6px;letter-spacing:.3px}
h2{font-size:17px;margin:44px 0 12px;padding-bottom:8px;border-bottom:1px solid var(--line)}
h3.sub3{font-size:14px;margin:26px 0 10px;color:#c8cede}
.sub{color:var(--muted);font-size:13px;margin-bottom:26px}
.meta{display:grid;grid-template-columns:repeat(auto-fit,minmax(210px,1fr));gap:12px;margin:22px 0 8px}
.meta div{background:var(--panel);border:1px solid var(--line);border-radius:8px;padding:12px 14px}
.meta .k{color:var(--muted);font-size:12px;margin-bottom:4px}
.meta .v{font-size:15px;font-weight:600}
table.grid{width:100%;border-collapse:collapse;background:var(--panel);
border:1px solid var(--line);border-radius:8px;overflow:hidden;font-size:13px}
table.grid th{background:#1d212a;text-align:left;padding:10px 12px;font-weight:600;
color:#c8cede;border-bottom:1px solid var(--line);font-size:12px}
table.grid td{padding:9px 12px;border-bottom:1px solid var(--line);vertical-align:top}
table.grid tr:last-child td{border-bottom:none}
.cid{font-family:ui-monospace,Consolas,monospace;color:#9fb4d8;font-weight:600}
.v{font-weight:600;white-space:nowrap}
.v .http{font-weight:400;color:var(--muted);font-size:11px;margin-top:2px}
.v.pass{color:var(--pass)} .v.fail{color:var(--fail)}
.v.warn{color:var(--warn)} .v.obs{color:var(--obs)}
.why{color:#c3cad8;font-size:12.5px;line-height:1.6}
.muted{color:var(--muted)}
.cards{display:grid;grid-template-columns:repeat(auto-fit,minmax(250px,1fr));gap:14px;margin:18px 0}
.cc{background:var(--panel);border:1px solid var(--line);border-radius:8px;padding:13px 15px}
.cch{color:var(--muted);font-size:11.5px;margin-bottom:7px}
.ccv{font-size:19px;font-weight:700;margin-bottom:6px}
.ccv.pass{color:var(--pass)} .ccv.fail{color:var(--fail)} .ccv.obs{color:var(--obs)}
.ccb{font-size:12.5px;color:#c3cad8}
.note{background:#161c26;border-left:3px solid var(--obs);padding:12px 15px;
border-radius:0 6px 6px 0;margin:16px 0;font-size:13px;color:#c3cad8}
.note.warn{border-left-color:var(--warn)}
.note code{background:#0c0f14;padding:1px 5px;border-radius:3px;font-size:12px;color:#9fb4d8}
.legend{display:flex;gap:18px;flex-wrap:wrap;margin:12px 0 4px;font-size:12px;color:var(--muted)}
.legend b.pass{color:var(--pass)} .legend b.fail{color:var(--fail)} .legend b.obs{color:var(--obs)}
ul.tight{margin:8px 0 0 18px;padding:0} ul.tight li{margin:5px 0;font-size:13px;color:#c3cad8}
details{background:var(--panel);border:1px solid var(--line);border-radius:8px;
padding:11px 15px;margin:11px 0}
summary{cursor:pointer;font-weight:600;font-size:13px;color:#c8cede}
pre{background:#0c0f14;border:1px solid var(--line);border-radius:6px;padding:11px;
overflow-x:auto;font-size:11.5px;line-height:1.55;color:#b9c3d6;margin:10px 0 0;
white-space:pre-wrap;word-break:break-word;max-height:340px}
"""


def build_raw_section(data: Dict[str, Any], title: str) -> str:
    out = ['<h3 class="sub3">%s 关键原始报文</h3>' % esc(title)]
    picks = ["A2", "C2", "C3", "R2", "W1", "B1", "B4", "T2", "T3"]
    by = index(data)
    for cid in picks:
        row = by.get(cid)
        if not row:
            continue
        raw = (row.get("raw") or "").strip()
        if not raw:
            continue
        out.append(
            '<details><summary>[%s] %s · %s · HTTP %s</summary><pre>%s</pre></details>'
            % (esc(cid), esc(row["title"]), esc(row["verdict"]), esc(row["status"]),
               esc(raw[:2600]))
        )
    return "".join(out)


def main() -> int:
    parser = argparse.ArgumentParser(description="渲染 vendor_retest HTML 报告")
    parser.add_argument("--glm", required=True)
    parser.add_argument("--ds", required=True)
    parser.add_argument("--out", required=True)
    args = parser.parse_args()

    glm = load(args.glm)
    ds = load(args.ds)
    gt = count_verdicts(glm)
    dt = count_verdicts(ds)

    parts: List[str] = []
    parts.append('<!DOCTYPE html><html lang="zh-CN"><head><meta charset="utf-8">')
    parts.append('<meta name="viewport" content="width=device-width,initial-scale=1">')
    parts.append("<title>渠道 382 / 469 整改建议复测报告</title>")
    parts.append("<style>%s</style></head><body><div class=\"wrap\">" % CSS)

    parts.append("<h1>渠道 382 / 469 整改建议复测报告</h1>")
    parts.append('<div class="sub">验证两份供应商整改建议文档所述缺陷在当前渠道上的修复状态 · '
                 '共 23 条用例 / 6 个分组 · 生成于 %s</div>'
                 % esc(datetime.now().strftime("%Y-%m-%d %H:%M")))

    parts.append('<div class="meta">')
    parts.append('<div><div class="k">渠道 382 · 模型</div><div class="v">glm-5.3</div></div>')
    parts.append('<div><div class="k">渠道 469 · 模型</div><div class="v">deepseek-v4.1-flash</div></div>')
    parts.append('<div><div class="k">382 判定</div><div class="v">'
                 'PASS %d / FAIL %d / OBSERVE %d</div></div>' % (gt["PASS"], gt["FAIL"], gt["OBSERVE"]))
    parts.append('<div><div class="k">469 判定</div><div class="v">'
                 'PASS %d / FAIL %d / OBSERVE %d</div></div>' % (dt["PASS"], dt["FAIL"], dt["OBSERVE"]))
    parts.append('<div><div class="k">网关</div><div class="v">pinducloud.com.cn</div></div>')
    parts.append("</div>")

    parts.append('<div class="legend"><span><b class="pass">PASS</b> 达标</span>'
                 '<span><b class="fail">FAIL</b> 有明确反证</span>'
                 '<span><b class="obs">OBSERVE</b> 需人工判读</span></div>')

    parts.append("<h2>一、差异项结论总表</h2>")
    parts.append('<div class="note">两份文档共 9 项差异，其中 7 项纳入复测；'
                 '无效模型 503 与性能 14 项按你的要求排除，未做任何用例。</div>')
    parts.append(build_conclusion_table())

    parts.append("<h2>二、通过率概览</h2>")
    parts.append('<div class="cards">')
    parts.append('<div class="cc"><div class="cch">渠道 382 · glm-5.3</div>'
                 '<div class="ccv pass">%d PASS</div><div class="ccb">%d FAIL · %d OBSERVE</div></div>'
                 % (gt["PASS"], gt["FAIL"], gt["OBSERVE"]))
    parts.append('<div class="cc"><div class="cch">渠道 469 · deepseek-v4.1-flash</div>'
                 '<div class="ccv pass">%d PASS</div><div class="ccb">%d FAIL · %d OBSERVE</div></div>'
                 % (dt["PASS"], dt["FAIL"], dt["OBSERVE"]))
    parts.append('<div class="cc"><div class="cch">两侧共同未修复</div>'
                 '<div class="ccv fail">2 项</div>'
                 '<div class="ccb">Responses 多轮续接 · 联网搜索</div></div>')
    parts.append("</div>")

    for index_no, (group, label, doc_ref) in enumerate(GROUPS, start=3):
        numeral = "一二三四五六七八九十"[index_no - 1] if index_no <= 10 else str(index_no)
        parts.append(
            "<h2>%s、%s <span class='muted' style='font-weight:400;font-size:12px'>（%s）</span></h2>"
            % (numeral, esc(label), esc(doc_ref))
        )
        parts.append(build_group_table(glm, ds, group))

    parts.append("<h2>九、方法与判读说明</h2>")
    parts.append('<div class="note warn"><strong>两处需要说明的判定修正</strong>'
                 '<ul class="tight">'
                 '<li>C3（换前缀对照）首轮曾误报 <code>cached_tokens=3712</code>，原因是上一轮运行把该对照前缀'
                 '写进了服务端缓存。已为每次运行引入独立 nonce，复跑后 C3 恢复为 0，对照臂有效。</li>'
                 '<li>C4/C5 最初与 C1/C2 共用长前缀，首次请求就读到 chat 臂预热的缓存，'
                 '无法证明 <code>cache_control</code> 被识别。已改为独立前缀空间（<code>long_prefix_anth</code>），'
                 '重跑后首请 read=0、二请 read=3712，结论才成立。</li>'
                 '</ul></div>')

    parts.append('<div class="note"><strong>思考开关（T 组）为何不给 PASS/FAIL</strong>：'
                 '单轮响应无法证明「开关是否生效」，只能给出 reasoning_tokens 梯度供人工判读。'
                 'glm 侧 <code>minimal</code> 被上游以 HTTP 400 明确拒绝（仅支持 low/high/max），'
                 '这属于档位集差异，不计为渠道缺陷，故记 OBSERVE 而非 FAIL。</div>')

    parts.append('<div class="note"><strong>凭据环境说明</strong>：首轮 22 条用例全部 403，'
                 '根因是测试令牌所属分组 <code>admin_test_3</code> 已在系统内被弃用，请求未抵达渠道。'
                 '调整令牌分组为 <code>default</code>（382/469 两个渠道均含该分组）后复测通过。'
                 '上表所有结论均来自调整之后的真实响应。</div>')

    parts.append("<h2>十、关键原始报文</h2>")
    parts.append(build_raw_section(glm, "渠道 382 glm-5.3"))
    parts.append(build_raw_section(ds, "渠道 469 deepseek-v4.1-flash"))

    parts.append('<h2>十一、附：复测命令</h2>')
    parts.append('<pre>python vendor_retest/run_vendor_retest.py --channel 382 --model glm-5.3\n'
                 'python vendor_retest/run_vendor_retest.py --channel 469 --model deepseek-v4.1-flash\n'
                 'python vendor_retest/run_vendor_retest.py --self-test   # 离线自检，不联网</pre>')

    parts.append("</div></body></html>")

    out_path = Path(args.out)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text("".join(parts), encoding="utf-8")
    print("HTML 已写入 %s（%d 字节）" % (out_path, out_path.stat().st_size))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
