#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""把「供应商测试报告」单页 HTML 提取成 admission_vendor36_runner.py 可直接消费的用例集 JSON。

设计目标
--------
1. **厂商中立**：不写死任何用例号 / 用例名 / 渠道号，也不做「#33 折叠、#35 截断」这类
   针对某一份报告的校准。同一套报告生成器吐出的 HTML 都能提。
2. **无损**：报告里每一条断言都落一条记录。参数解析不出来、或 runner 没有对应类型时，
   标 ``runner_supported=false`` 并降为 advisory（不参与阻塞判定），同时在摘要里计数，
   绝不静默丢弃、也绝不伪装成通过。
3. **可执行**：字段名严格对齐 ``admission_vendor36_runner.eval_assert()`` 实际读取的键：
   expect_status / not_in / path / selector / target / op / needle / min_len / min
   / max / field / expect / header / min_chunks / expr。
4. **可自检**：``--self-check`` 校验产出的 kind、path 完整性，等价于 runner ``--self-test``
   的前置检查，但不需要联网、不需要凭据。

用法
----
    # 提取（默认顺手自检）
    python scripts/extract_vendor_report_cases.py \
        --report reports/2026-12/xxx.html \
        --out    scripts/admission_cases_xxx.json

    # 只看摘要，不写文件
    python scripts/extract_vendor_report_cases.py --report xxx.html --out - --summary-only

    # 有断言没解析出参数就报错退出（CI 用）
    ... --strict

    # 提取出来的用例集直接喂给 runner
    python scripts/admission_vendor36_runner.py \
        --cases scripts/admission_cases_xxx.json --channel 421 --model xxx --only 1,30

退出码
------
    0  正常
    2  报告结构不是预期形态（找不到用例）
    3  --strict 下存在提取缺陷（正则没提取出来）
"""

from __future__ import annotations

import argparse
import html as html_mod
import json
import re
import sys
from collections import Counter, OrderedDict
from pathlib import Path

EXTRACTOR = "extract_vendor_report_cases.py v1.0"
MID = " \u00b7 "  # 报告里分隔 状态/类型/描述/证据 的 " · "

# 是否把报告里的完整响应体/分片时间线一并写进用例集。
# 默认关：单份报告就能到 7MB+，而 runner 完全不需要它，只会拖慢加载。
KEEP_PAYLOAD = False

# 真正「提不出来」的错误前缀。只有这些才算提取缺陷，值得 --strict 拦下；
# 「runner 没有这个断言类型」是已知、可枚举的能力边界，不算提取缺陷。
PARSE_DEFECT_PREFIXES = ("未解析出", "未知断言类型")

# admission_vendor36_runner.eval_assert() 已经实现的断言类型。
RUNNER_KINDS = frozenset({
    "http_status", "http_status_not_in",
    "jsonpath_exists", "jsonpath_not_exists", "jsonpath_not_empty",
    "jsonpath_gt", "jsonpath_eq", "jsonpath_len_gt", "jsonpath_contains",
    "jsonpath_math_compare", "stream_chunk_jsonpath",
    "usage_range", "finish_reason", "header_exists",
    "sse_has_chunks", "sse_done",
    "json_object", "json_schema", "assertion_expression",
})

# 需要 path 才能求值的类型（自检用）。
NEEDS_PATH = frozenset({
    "jsonpath_exists", "jsonpath_not_exists", "jsonpath_not_empty",
    "jsonpath_gt", "jsonpath_eq", "jsonpath_len_gt", "jsonpath_contains",
    "stream_chunk_jsonpath",
})

OP_MAP = {
    "gt": ">", "gte": ">=", "lt": "<", "lte": "<=",
    "eq": "eq", "ne": "!=", "=": "eq", "==": "eq",
    ">": ">", ">=": ">=", "<": "<", "<=": "<=", "≥": ">=", "≤": "<=",
}

NUM = r"-?\d+(?:\.\d+)?"
PATH = r"\$\S+?"          # JSONPath，非贪婪
PATH_STRICT = r"\$[^\s=，,]+"


# --------------------------------------------------------------------------- #
# HTML 小工具
# --------------------------------------------------------------------------- #
def strip_tags(s: str) -> str:
    """去标签 + 反转义 + 压空白，保留正文里重要的 < > " ' 。"""
    s = re.sub(r"(?is)<br\s*/?>", "\n", s)
    s = re.sub(r"<[^>]+>", "", s)
    s = html_mod.unescape(s)
    s = s.replace("\u00a0", " ")
    return s.strip()


def first(regex: str, s: str, group: int = 1, default: str = "") -> str:
    m = re.search(regex, s, re.S)
    return strip_tags(m.group(group)) if m else default


def to_num(s: str):
    """'3000' -> 3000；'-1.5' -> -1.5；其它原样返回。"""
    s = (s or "").strip()
    if re.fullmatch(NUM, s):
        return float(s) if "." in s else int(s)
    return s


# --------------------------------------------------------------------------- #
# 页头：概览 / 指标 / 比较组
# --------------------------------------------------------------------------- #
def parse_overview(html: str) -> dict:
    ov = OrderedDict()
    for m in re.finditer(
            r'<div class="overview-item">\s*<span class="overview-label">(.*?)</span>\s*'
            r'<span class="overview-value">(.*?)</span>', html, re.S):
        ov[strip_tags(m.group(1))] = strip_tags(m.group(2))
    return ov


def parse_metrics(html: str) -> dict:
    out = OrderedDict()
    blk = re.search(r'<div class="metrics">(.*?)</div>\s*</section>', html, re.S)
    if not blk:
        return out
    for m in re.finditer(r"<div>\s*<span>(.*?)</span>\s*<strong[^>]*>(.*?)</strong>", blk.group(1), re.S):
        out[strip_tags(m.group(1))] = strip_tags(m.group(2))
    prog = re.search(r'<div class="progress-label">\s*<strong>(.*?)</strong>\s*<span>(.*?)</span>', html, re.S)
    if prog:
        out["进度"] = strip_tags(prog.group(1))
        out["进度百分比"] = strip_tags(prog.group(2))
    return out


def parse_comparison(html: str) -> list:
    """统计比较组（跨用例的 AVG/p50 这类派生规则）。"""
    groups = []
    for gm in re.finditer(r'<details class="comparison-group"[^>]*>(.*?)</details>', html, re.S):
        body = gm.group(1)
        summ = re.search(r"<summary>(.*?)</summary>", body, re.S)
        spans = [strip_tags(x) for x in re.findall(r"<span[^>]*>(.*?)</span>", summ.group(1), re.S)] \
            if summ else []
        rules = []
        for rm in re.finditer(r"<tr>(.*?)</tr>", body, re.S):
            tds = [strip_tags(x) for x in re.findall(r"<td[^>]*>(.*?)</td>", rm.group(1), re.S)]
            if len(tds) >= 5:
                rules.append({
                    "rule": tds[0], "metric": tds[1], "compare": tds[2],
                    "result": tds[3], "note": tds[4],
                })
        groups.append({
            "name": strip_tags(re.search(r"<strong>(.*?)</strong>", summ.group(1), re.S).group(1))
            if summ and re.search(r"<strong>(.*?)</strong>", summ.group(1), re.S) else "",
            "headline": spans,
            "rules": rules,
        })
    return groups


# --------------------------------------------------------------------------- #
# 模版组（template-group）与用例分组（case-group）
# --------------------------------------------------------------------------- #
def parse_templates(html: str, case_offsets: dict) -> list:
    """把 <details class="template-group"> 与其中的 case-group 映射成模版 + case_no 列表。

    case_offsets: {case_no: 在 html 中的起止 (start, end)}
    """
    templates = []
    for m in re.finditer(r'<details class="template-group">(.*?)</details>\s*(?=<details class="template-group">|<section class="case-group">|</section>)',
                         html, re.S):
        block = m.group(1)
        start, end = m.start(), m.end()
        summ = re.search(r'<summary class="template-group-heading">(.*?)</summary>', block, re.S)
        if not summ:
            continue
        name = first(r"<strong>(.*?)</strong>", summ.group(1))
        spans = [strip_tags(x) for x in re.findall(r"<span[^>]*>(.*?)</span>", summ.group(1), re.S)]
        constraint_raw = next((s for s in spans if "通过" in s and "阻塞" in s or "至少" in s), "")
        if "至少" in constraint_raw:
            constraint = "at_least_one"
        elif "全部通过" in constraint_raw or "阻塞" in constraint_raw:
            constraint = "all"
        else:
            constraint = ""
        nos = sorted(no for no, (cs, ce) in case_offsets.items() if start <= cs < end)
        templates.append({
            "name": name,
            "constraint": constraint,
            "constraint_raw": constraint_raw,
            "spans": spans,
            "case_nos": nos,
        })
    # 未归入任何模版组的用例：报告里由 <strong>未归入模板组</strong> 的 case-group 承载
    covered = {no for t in templates for no in t["case_nos"]}
    orphan = sorted(set(case_offsets) - covered)
    if orphan:
        templates.append({
            "name": "未归入模板组",
            "constraint": "",
            "constraint_raw": "",
            "spans": [],
            "case_nos": orphan,
        })
    return templates


def parse_case_groups(html: str, case_offsets: dict) -> list:
    groups = []
    for m in re.finditer(r'<section class="case-group">(.*?)(?=<section class="case-group">|</details>|</section>)',
                         html, re.S):
        block, start = m.group(1), m.start()
        head = re.search(r'<div class="case-group-heading">(.*?)</div>', block, re.S)
        if not head:
            continue
        name = first(r"<strong>(.*?)</strong>", head.group(1))
        spans = [strip_tags(x) for x in re.findall(r"<span[^>]*>(.*?)</span>", head.group(1), re.S)]
        nos = sorted(no for no, (cs, _) in case_offsets.items() if start <= cs <= m.end())
        groups.append({"name": name, "spans": spans, "case_nos": nos})
    return groups


# --------------------------------------------------------------------------- #
# 断言解析
# --------------------------------------------------------------------------- #
def _unwrap_multi(ev: str):
    """处理「路径 任一匹配（具体路径）：判定」这一族证据文本。

    返回 (concrete_path_or_None, verdict_text)。
    """
    m = re.search(r"(.+?)\s*任一匹配（(.+?)）\s*[：:]\s*(.*)$", ev, re.S)
    if not m:
        return None, ev
    return m.group(2).strip(), m.group(3).strip()


def _parse_cmp_tail(ev: str):
    """解析 '<PATH>=<值> 期望 <op> <目标>' 这一通用形态。

    兼容两种证据写法：
      - 有值：$.usage.prompt_tokens=4935 期望 > 3000
      - 无值（报告判失败）：$.usage.prompt_tokens 无值满足 > 3000
    """
    m = re.search(
        rf"(?P<path>{PATH_STRICT})\s*=\s*(?P<actual>[^\s，,]*)\s*期望\s*"
        rf"(?P<op>gt|gte|lt|lte|eq|ne|>=|<=|==|=|>|<|≥|≤)?\s*(?P<target>.+?)\s*$",
        ev, re.S)
    if m:
        return {
            "path": m.group("path"),
            "actual_in_report": m.group("actual"),
            "op": OP_MAP.get((m.group("op") or "eq").strip(), "eq"),
            "target": to_num(m.group("target").strip()),
        }
    m = re.search(
        rf"(?P<path>{PATH_STRICT})\s*无值满足\s*"
        rf"(?P<op>gt|gte|lt|lte|eq|ne|>=|<=|==|=|>|<|≥|≤)\s*(?P<target>.+?)\s*$",
        ev, re.S)
    if m:
        return {
            "path": m.group("path"),
            "actual_in_report": None,
            "op": OP_MAP.get(m.group("op").strip(), "eq"),
            "target": to_num(m.group("target").strip()),
        }
    return None


def parse_assert(li_raw: str, cls: str) -> dict:
    """一条 <li class="ok|bad|skip">[状态] 类型 · 描述 · 证据</li> -> 断言对象。"""
    text = strip_tags(li_raw)
    m = re.match(r"^\[([^\]]+)\]\s*(.*)$", text, re.S)
    status, rest = (strip_tags(m.group(1)), m.group(2)) if m else ("", text)

    parts = rest.split(MID)
    kind = parts[0].strip()
    if len(parts) >= 3:
        desc, evid = MID.join(parts[1:-1]).strip(), parts[-1].strip()
    elif len(parts) == 2:
        desc, evid = parts[1].strip(), ""
    else:
        desc, evid = "", ""

    # 「任一匹配（具体路径）」族：具体路径已由报告解析好，直接用它
    concrete, verdict = _unwrap_multi(evid)
    probe = verdict if concrete else evid

    a: dict = {
        "kind": kind,
        "status_in_report": status,
        "optional": status in ("跳过", "待执行"),
        "desc": desc,
        "evidence": evid,
        "raw": text,
    }
    if cls:
        a["li_class"] = cls

    def fail(reason: str):
        a["runner_kind"] = None
        a["runner_supported"] = False
        a["severity"] = "advisory"
        a["parse_error"] = reason
        return a

    # ---------------- HTTP 状态 ----------------
    if kind == "http_status":
        m = re.search(rf"status=(\d+)\s*期望\s*(\d+)", probe) or \
            re.search(rf"status=(\d+)\s*期望\s*(\d+)", text)
        if not m:
            return fail("http_status 未解析出期望码")
        a.update({"expect_status": int(m.group(2)), "actual_in_report": int(m.group(1)),
                  "runner_kind": "http_status", "runner_supported": True, "severity": "blocking"})
        return a

    if kind == "http_status_in":
        m = re.search(rf"status=(\d+)\s*期望∈\[([^\]]+)\]", probe) or \
            re.search(rf"status=(\d+)\s*期望∈\[([^\]]+)\]", text)
        if not m:
            return fail("http_status_in 未解析出候选码集合")
        allowed = [int(x) for x in re.findall(r"\d+", m.group(2))]
        a.update({"in_status": allowed, "actual_in_report": int(m.group(1))})
        if len(allowed) == 1:
            a.update({"expect_status": allowed[0], "runner_kind": "http_status",
                      "runner_supported": True, "severity": "blocking",
                      "mapped_from": "http_status_in(单值)"})
        else:
            # 多码候选（如 400/422 都算合法）runner 表达不了，降级但不能丢
            a.update({"runner_kind": None, "runner_supported": False, "severity": "advisory",
                      "parse_error": f"runner 不支持 status ∈ {allowed} 的多码候选"})
        return a

    # ---------------- 通用 JSONPath 比较 ----------------
    if kind in ("jsonpath_eq", "jsonpath_gt", "jsonpath_lt", "jsonpath_math_compare"):
        if kind == "jsonpath_math_compare":
            m = re.search(rf"({PATH_STRICT})\s*=\s*({NUM})\s*期望\s*(\w+|>=|<=|>|<)\s*"
                          rf"\(({PATH_STRICT})\s*\)\s*=\s*({NUM})", probe)
            if not m:
                return fail("jsonpath_math_compare 未解析出左右值")
            a.update({
                "left": m.group(1), "left_value_in_report": to_num(m.group(2)),
                "cmp": OP_MAP.get(m.group(3), m.group(3)),
                "right": re.sub(r"\s+", "", m.group(4)),
                "right_value": to_num(m.group(5)),
                "runner_kind": "jsonpath_math_compare", "runner_supported": True,
                "severity": "blocking",
            })
            return a

        p = _parse_cmp_tail(probe) or _parse_cmp_tail(text)
        if not p:
            return fail(f"{kind} 未解析出 path/期望值")
        if kind == "jsonpath_eq":
            p["op"] = "eq"
            rk = "jsonpath_eq"
        elif kind == "jsonpath_gt":
            p["op"] = p["op"] if p["op"] not in ("eq",) else ">"
            rk = "jsonpath_gt"
        else:  # jsonpath_lt -> 复用 runner 的 jsonpath_gt（它按 a["op"] 比较）
            p["op"] = "<" if p["op"] == "eq" else p["op"]
            rk = "jsonpath_gt"
        a.update(p)
        a.update({"runner_kind": rk, "runner_supported": True, "severity": "blocking"})
        if kind == "jsonpath_lt":
            a["mapped_from"] = "jsonpath_lt -> jsonpath_gt(op='<')"
        return a

    # ---------------- 存在 / 空 / 非空 ----------------
    if kind in ("jsonpath_exists", "jsonpath_not_exists", "jsonpath_not_empty", "jsonpath_empty"):
        path = concrete
        if not path:
            m = re.search(rf"({PATH_STRICT})\s*(不存在|意外存在|存在|非空|为空)", probe)
            if m:
                path = m.group(1)
        if not path:
            return fail(f"{kind} 未解析出 path")
        a["path"] = path
        if kind == "jsonpath_empty":
            a.update({"runner_kind": None, "runner_supported": False, "severity": "advisory",
                      "parse_error": "runner 无 jsonpath_empty（缺失/null/空/空数组 都算空）"})
            return a
        a.update({"runner_kind": kind, "runner_supported": True, "severity": "blocking"})
        return a

    # ---------------- 文本长度 ----------------
    if kind == "jsonpath_len_gt":
        m = re.search(rf"({PATH_STRICT})\s*长度\s*=\s*(\d+)\s*期望\s*>\s*(\d+)", probe)
        if not m:
            return fail("jsonpath_len_gt 未解析出长度阈值")
        a.update({"path": m.group(1), "actual_len_in_report": int(m.group(2)),
                  "min_len": int(m.group(3)),
                  "runner_kind": "jsonpath_len_gt", "runner_supported": True,
                  "severity": "blocking"})
        return a

    # ---------------- 包含 / 包含任一 / 不含任一 ----------------
    if kind == "jsonpath_contains":
        m = re.search(rf"({PATH_STRICT})\s*包含\s*[\"'](.+?)[\"']", probe) or \
            re.search(r"包含\s*[\"'](.+?)[\"']", desc)
        if not m:
            return fail("jsonpath_contains 未解析出 needle")
        path = m.group(1) if m.lastindex and m.lastindex >= 2 else "$.choices[0].message.content"
        needle = m.group(m.lastindex) if m.lastindex else ""
        a.update({"path": path, "needle": needle,
                  "runner_kind": "jsonpath_contains", "runner_supported": True,
                  "severity": "blocking"})
        return a

    if kind in ("jsonpath_contains_any", "jsonpath_not_contains_any"):
        m = re.search(rf"({PATH_STRICT})\s*(不)?包含任一\[([^\]]*)\]", probe) or \
            re.search(r"(不)?包含任一\[([^\]]*)\]", probe)
        if not m:
            return fail(f"{kind} 未解析出候选词列表")
        if m.lastindex and m.lastindex >= 3:
            a["path"] = m.group(1)
            cands = m.group(3)
        else:
            cands = m.group(2)
        a["candidates"] = cands.split()
        a.update({"runner_kind": None, "runner_supported": False, "severity": "advisory",
                  "parse_error": f"runner 无 {kind}（候选集合语义）"})
        return a

    # ---------------- 引擎抽取文本包含 ----------------
    if kind == "contains":
        m = re.search(r"包含\s*[\"'](.+?)[\"']", probe) or re.search(r"包含\s*[\"'](.+?)[\"']", desc)
        if not m:
            return fail("contains 未解析出关键词")
        a.update({"path": "$.choices[0].message.content", "needle": m.group(1),
                  "runner_kind": "jsonpath_contains", "runner_supported": True,
                  "severity": "blocking",
                  "mapped_from": "contains -> jsonpath_contains($.choices[0].message.content)"})
        return a

    # ---------------- 工具调用数量 ----------------
    if kind == "tool_call":
        m = re.search(r"tool_calls\s*=\s*(\d+)\s*期望\s*≥\s*(\d+)", probe)
        if not m:
            return fail("tool_call 未解析出数量下界")
        n, lo = int(m.group(1)), int(m.group(2))
        a.update({"path": "$.choices[0].message.tool_calls", "min_len": max(lo - 1, 0),
                  "actual_in_report": n, "want_at_least": lo,
                  "runner_kind": "jsonpath_len_gt", "runner_supported": True,
                  "severity": "blocking",
                  "mapped_from": f"tool_call(>= {lo}) -> jsonpath_len_gt(min_len={max(lo - 1, 0)})"})
        return a

    # ---------------- 停止原因 ----------------
    if kind == "finish_reason":
        m = re.search(r"finish_reason=(\w+)\s*期望\s*(\w+)", probe) or \
            re.search(r"finish_reason=(\w+)\s*期望\s*(\w+)", text)
        if not m:
            return fail("finish_reason 未解析出期望值")
        a.update({"expect": m.group(2), "actual_in_report": m.group(1),
                  "runner_kind": "finish_reason", "runner_supported": True,
                  "severity": "blocking"})
        return a

    # ---------------- usage 区间 ----------------
    if kind == "usage_range":
        m = re.search(rf"usage\.(\w+)\s*=\s*({NUM})\s*期望∈\[({NUM}),\s*({NUM})\]", probe)
        if not m:
            return fail("usage_range 未解析出区间")
        a.update({"field": "usage." + m.group(1), "actual_in_report": to_num(m.group(2)),
                  "min": to_num(m.group(3)), "max": to_num(m.group(4)),
                  "runner_kind": "usage_range", "runner_supported": True,
                  "severity": "blocking"})
        return a

    # ---------------- SSE ----------------
    if kind == "sse_has_chunks":
        m = re.search(r"SSE chunks=(\d+)", probe) or re.search(r"SSE chunks=(\d+)", text)
        lo = re.search(r"不少于\s*(\d+)", desc)
        a.update({"min_chunks": int(lo.group(1)) if lo else 2,
                  "actual_in_report": int(m.group(1)) if m else None,
                  "runner_kind": "sse_has_chunks", "runner_supported": True,
                  "severity": "blocking"})
        return a

    if kind == "sse_done":
        a.update({"runner_kind": "sse_done", "runner_supported": True, "severity": "blocking"})
        return a

    if kind == "header_exists":
        a.update({"runner_kind": "header_exists", "runner_supported": True,
                  "severity": "blocking"})
        return a

    # ---------------- 结构化输出 ----------------
    if kind == "json_object":
        a.update({"runner_kind": "json_object", "runner_supported": True,
                  "severity": "blocking"})
        return a

    if kind == "json_schema":
        a.update({"schema_from_request": True,
                  "runner_kind": "json_schema", "runner_supported": True,
                  "severity": "blocking",
                  "schema_note": "schema 取自请求体 $.response_format.json_schema.schema"})
        return a

    # ---------------- 逻辑表达式 ----------------
    if kind in ("assertion_expression", "repeat_assertion_expression"):
        m = re.search(r"(?:断言逻辑|重复统计逻辑)\s*(.+?)(?:[：:](?!.*[：:])\s*(.*))?$", desc, re.S)
        expr = (m.group(1) if m else desc).strip()
        expr = re.split(r"[：:]", expr)[0].strip()
        if not expr:
            return fail(f"{kind} 未解析出表达式")
        a["expr"] = expr
        if kind == "repeat_assertion_expression":
            a.update({"runner_kind": None, "runner_supported": False, "severity": "advisory",
                      "parse_error": "repeat_assertion_expression 语义是「重复 N 次统计后求值」，"
                                     "runner 的 assertion_expression 只对单次执行求值，不可等价映射"})
            return a
        got = re.search(r"[：:]\s*(\S+)\s*$", desc)
        if got:
            a["actual_in_report"] = got.group(1)
        a.update({"runner_kind": "assertion_expression", "runner_supported": True,
                  "severity": "blocking"})
        return a

    # ---------------- 流式分片路径 ----------------
    if kind == "stream_chunk_jsonpath":
        # 形态一（有值）：流式第 6 块 $.usage.prompt_tokens=41，期望 gt 0
        m = re.search(rf"流式第\s*(\d+)\s*块\s+({PATH_STRICT})\s*=\s*([^，,]*)\s*，\s*期望\s*"
                      rf"(\w+)\s*(.*)$", probe)
        if m:
            actual = to_num(m.group(3))
            target, op = to_num(m.group(5).strip()), OP_MAP.get(m.group(4), "eq")
        else:
            # 形态二（无值，即报告判失败的那条）：流式第 8 块 $.usage.prompt_tokens 无值满足 gt 0
            m = re.search(rf"流式第\s*(\d+)\s*块\s+({PATH_STRICT})\s*无值满足\s*(\w+)\s*(.*)$", probe)
            if not m:
                return fail("stream_chunk_jsonpath 未解析出 path/期望值")
            actual, target, op = None, to_num(m.group(4).strip()), OP_MAP.get(m.group(3), "eq")
        a.update({
            "path": m.group(2), "selector": "last",
            "chunk_index_in_report": int(m.group(1)),
            "actual_in_report": actual,
            "op": op, "target": target,
            "runner_kind": "stream_chunk_jsonpath", "runner_supported": True,
            "severity": "blocking",
        })
        return a

    # ---------------- runner 尚未实现的类型：保留原样，降为 advisory ----------------
    if kind == "stream_chunk_match_jsonpath":
        a.update({"runner_kind": None, "runner_supported": False, "severity": "advisory",
                  "parse_error": "需先按条件定位分片再取路径，runner 的分片断言只支持「末块」，无法等价表达",
                  "evidence_note": probe})
        return a

    if kind == "jsonpath_stat":
        m = re.search(rf"(avg|sum|p50|p75|p95)\((\d+)\s*个样本\)=({NUM})\s*[，,]\s*期望\s*(\w+)\s*({NUM})", probe)
        path = re.search(rf"JSONPath 数值\s*({PATH_STRICT})", desc)
        if m:
            a.update({"path": path.group(1) if path else "", "stat": m.group(1),
                      "samples": int(m.group(2)), "stat_value_in_report": to_num(m.group(3)),
                      "op": OP_MAP.get(m.group(4), m.group(4)), "target": to_num(m.group(5))})
            reason = "跨多次重复执行的统计断言，需 repeat 执行框架；runner 只跑单次"
        else:
            reason = "jsonpath_stat 未解析出统计参数"
        a.update({"runner_kind": None, "runner_supported": False, "severity": "advisory",
                  "parse_error": reason})
        return a

    if kind == "case_stat_compare":
        m = re.search(rf"AVG\s*({NUM})\s*([<>])\s*({NUM})\s*（(.+?)\s+vs\s+(.+?)）", probe)
        if m:
            a.update({"stat": "avg", "left_value_in_report": to_num(m.group(1)),
                      "op": m.group(2), "right_value_in_report": to_num(m.group(3)),
                      "left_case": m.group(4).strip(), "right_case": m.group(5).strip()})
            reason = "跨用例统计对比，需 repeat 执行 + 跨用例汇总；runner 不做跨用例断言"
        else:
            reason = "case_stat_compare 未解析出对比参数"
        a.update({"runner_kind": None, "runner_supported": False, "severity": "advisory",
                  "parse_error": reason})
        return a

    return fail(f"未知断言类型 {kind!r}")


# --------------------------------------------------------------------------- #
# 用例 / 步骤
# --------------------------------------------------------------------------- #
def parse_steps(inner: str) -> list:
    blocks = re.split(r"<h4>第\s*(\d+)\s*步（(.*?)）</h4>", inner)
    if len(blocks) == 1:
        # 单步用例：没有 <h4>，正文紧跟 meta 段落
        tail = inner.split("</p>", 1)[-1] if "</p>" in inner else inner
        return [{"step": 1, "label": "", "block": tail}]
    steps = []
    for k in range(1, len(blocks), 3):
        steps.append({"step": int(blocks[k]), "label": blocks[k + 1].strip(), "block": blocks[k + 2]})
    return steps


def parse_step_block(block: str) -> dict:
    out: dict = {"url": "", "request": {"body": None, "headers": None},
                 "response": None, "response_headers": None,
                 "chunks": [], "asserts_raw": []}
    for hm in re.finditer(r"<h5>(.*?)</h5>(.*?)(?=<h5>|$)", block, re.S):
        title = strip_tags(hm.group(1))
        payload = hm.group(2)
        if title == "断言":
            ul = re.search(r'<ul class="asserts">(.*?)</ul>', payload, re.S)
            if ul:
                for li in re.finditer(r'<li\b([^>]*)>(.*?)</li>', ul.group(1), re.S):
                    cls = re.search(r'class="([^"]*)"', li.group(1))
                    out["asserts_raw"].append((li.group(0), cls.group(1) if cls else ""))
            continue
        pre = re.search(r"<pre>(.*?)</pre>", payload, re.S)
        if not pre:
            continue
        raw = html_mod.unescape(pre.group(1))
        if title == "请求 URL":
            out["url"] = raw.strip()
        elif title.startswith("分片时间线"):
            for ln in raw.splitlines():
                ln = ln.strip()
                if not ln:
                    continue
                out["chunks"].append(ln)
        else:
            try:
                obj = json.loads(raw)
            except ValueError:
                obj = raw
            if title == "请求体":
                out["request"]["body"] = obj
            elif title == "请求头":
                out["request"]["headers"] = obj
            elif title == "响应体":
                out["response"] = obj
            elif title == "响应头":
                out["response_headers"] = obj
    return out


def _digest(parsed: dict) -> dict:
    """把报告里的响应体压成一条紧凑摘要（给排障看，不给 runner 用）。"""
    resp = parsed.get("response")
    resp = resp if isinstance(resp, dict) else {}
    usage = resp.get("usage") if isinstance(resp.get("usage"), dict) else None
    finish = None
    choices = resp.get("choices")
    if isinstance(choices, list) and choices and isinstance(choices[0], dict):
        finish = choices[0].get("finish_reason")
    chunks = parsed.get("chunks") or []
    return OrderedDict([
        ("has_body", bool(resp)),
        ("model", resp.get("model")),
        ("finish_reason", finish),
        ("usage", usage),
        ("chunk_count", len(chunks)),
    ])


def parse_cases(html: str):
    cases, offsets = [], {}
    for m in re.finditer(r'<details class="case">(.*?)</details>', html, re.S):
        inner = m.group(1)
        idx = first(r'<span class="idx">(.*?)</span>', inner)
        no_m = re.match(r"(\d+)", idx)
        if not no_m:
            continue
        no = int(no_m.group(1))
        offsets[no] = (m.start(), m.end())

        status_txt = first(r'<span class="status[^"]*">(.*?)</span>', inner)
        meta = first(r'<p class="meta">(.*?)</p>', inner)
        steps = []
        for st in parse_steps(inner):
            parsed = parse_step_block(st["block"])
            asserts = [parse_assert(raw, cls) for raw, cls in parsed.pop("asserts_raw")]
            body = parsed["request"]["body"] or {}
            step_doc = {
                "step": st["step"],
                "label": st["label"],
                "stream": bool(isinstance(body, dict) and body.get("stream")),
                "request": parsed["request"],
                "url": parsed["url"],
                "asserts": asserts,
                # 报告里观测到的结果只留一份紧凑摘要：runner 用不上原始报文，
                # 但排障时要能一眼看出「当时到底返回了什么」。
                "report_observed": _digest(parsed),
            }
            if KEEP_PAYLOAD:
                step_doc.update({
                    "report_response": parsed["response"],
                    "report_response_headers": parsed["response_headers"],
                    "report_chunks": parsed["chunks"],
                })
            steps.append(step_doc)
        cases.append({
            "no": no,
            "group": first(r"分组：(.*?)(?:\u3000·|$)", meta),
            "name": first(r'<span class="name">(.*?)</span>', inner),
            "description": first(r'<span class="description">(.*?)</span>', inner),
            "report_verdict": status_txt.split(MID.strip())[0].strip() if status_txt else "",
            "report_status_text": status_txt,
            "report_duration": first(r'<span class="duration">(.*?)</span>', inner),
            "report_tokens": first(r'<span class="tokens">(.*?)</span>', inner),
            "report_meta": meta,
            "steps": steps,
        })
    return cases, offsets


# --------------------------------------------------------------------------- #
# 自检
# --------------------------------------------------------------------------- #
def self_check(doc: dict) -> list:
    problems = []
    seen = set()
    for c in doc["cases"]:
        if c["no"] in seen:
            problems.append(f"用例号重复: {c['no']}")
        seen.add(c["no"])
        if not c["steps"]:
            problems.append(f"#{c['no']} 没有步骤")
        for s in c["steps"]:
            if not s["asserts"]:
                problems.append(f"#{c['no']} 第{s['step']}步 没有断言")
            for a in s["asserts"]:
                where = f"#{c['no']} 第{s['step']}步 [{a['kind']}]"
                if not a.get("runner_supported"):
                    continue
                if a["runner_kind"] not in RUNNER_KINDS:
                    problems.append(f"{where} runner_kind={a['runner_kind']} 不在 runner 白名单")
                if a["runner_kind"] in NEEDS_PATH and not a.get("path"):
                    problems.append(f"{where} 缺 path")
                if a["runner_kind"] == "jsonpath_contains" and a.get("needle") in (None, ""):
                    problems.append(f"{where} 缺 needle")
                if a["runner_kind"] == "usage_range" and not a.get("field"):
                    problems.append(f"{where} 缺 field")
                if a["runner_kind"] == "finish_reason" and not a.get("expect"):
                    problems.append(f"{where} 缺 expect")
                if a["runner_kind"] == "assertion_expression" and not a.get("expr"):
                    problems.append(f"{where} 缺 expr")
    return problems


# --------------------------------------------------------------------------- #
# 主流程
# --------------------------------------------------------------------------- #
def build(report_path: Path) -> tuple[dict, dict]:
    html = report_path.read_text(encoding="utf-8", errors="replace")
    html = re.sub(r"(?is)<style.*?</style>", "", html)
    html = re.sub(r"(?is)<script.*?</script>", "", html)

    cases, offsets = parse_cases(html)
    if not cases:
        raise SystemExit(f"[FAIL] 报告里找不到 <details class=\"case\">：{report_path}")

    overview = parse_overview(html)
    metrics = parse_metrics(html)
    templates = parse_templates(html, offsets)
    case_groups = parse_case_groups(html, offsets)
    comparison = parse_comparison(html)

    model_id = overview.get("模型 ID") or first(r"<h1>测试报告\s*(.*?)</h1>", html)
    # 报告里这一项叫「模型协议」；早期版本叫「协议」，两种都认
    protocol = overview.get("模型协议") or overview.get("协议", "")
    all_asserts = [a for c in cases for s in c["steps"] for a in s["asserts"]]

    status_counter = Counter(a["status_in_report"] for a in all_asserts)
    kind_counter = Counter(a["kind"] for a in all_asserts)
    runnable = [a for a in all_asserts if a.get("runner_supported")]
    blocked = [a for a in all_asserts if not a.get("runner_supported") and not a["optional"]]

    doc = OrderedDict([
        ("meta", OrderedDict([
            ("source_report", str(report_path)),
            ("report_title", first(r"<h1>(.*?)</h1>", html)),
            ("source_model_id", model_id),
            ("protocol", protocol),
            ("platform", overview.get("平台 / 供应商", "")),
            ("api_url", overview.get("API 地址", "")),
            ("report_status", overview.get("状态", "")),
            ("report_window", f"{overview.get('开始时间', '')} ~ {overview.get('结束时间', '')}"),
            ("report_metrics", metrics),
            ("total_cases", len(cases)),
            ("total_steps", sum(len(c["steps"]) for c in cases)),
            ("total_assertions", len(all_asserts)),
            ("assertion_status_counts", dict(status_counter)),
            ("assertion_kind_counts", dict(kind_counter)),
            ("runner_runnable_assertions", len(runnable)),
            ("runner_blocking_unsupported", len(blocked)),
            ("note", "runner_kind 为 null 的断言 runner 无法求值，已降为 advisory，"
                     "既不冒充通过也不阻塞；需要时按 parse_error 补 runner 实现。"),
            ("extractor", EXTRACTOR),
        ])),
        ("templates", templates),
        ("case_groups", case_groups),
        ("comparison", comparison),
        ("cases", cases),
    ])
    stats = {
        "asserts": len(all_asserts),
        "status": dict(status_counter),
        "unsupported": Counter(
            a["kind"] for a in all_asserts
            if not a.get("runner_supported") and not a["optional"]),
        "unsupported_optional": sum(
            1 for a in all_asserts if not a.get("runner_supported") and a["optional"]),
        "runnable": len(runnable),
        "blocking_unsupported": len(blocked),
    }
    return doc, stats


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="供应商测试报告 HTML -> 用例集 JSON")
    ap.add_argument("--report", required=True, help="报告 HTML 路径")
    ap.add_argument("--out", default="-", help="输出 JSON；'-' 表示不写文件（默认）")
    ap.add_argument("--strict", action="store_true",
                    help="存在提取缺陷（正则没提取出来）即退出码 3；"
                         "runner 缺断言类型不算缺陷，只报数")
    ap.add_argument("--no-self-check", action="store_true", help="跳过产物自检")
    ap.add_argument("--summary-only", action="store_true", help="只打印摘要")
    ap.add_argument("--with-payload", action="store_true",
                    help="把报告里的完整响应体/分片时间线一并写入（体积可涨 10 倍以上，排障时才用）")
    args = ap.parse_args(argv)

    global KEEP_PAYLOAD
    KEEP_PAYLOAD = bool(args.with_payload)

    rp = Path(args.report)
    if not rp.is_absolute():
        rp = Path.cwd() / rp
    if not rp.exists():
        print(f"[FAIL] 报告不存在：{rp}")
        return 2

    doc, stats = build(rp)
    meta = doc["meta"]

    print("=" * 78)
    print(f"报告        {rp.name}")
    print(f"模型        {meta['source_model_id']}    协议 {meta['protocol']}    状态 {meta['report_status']}")
    print(f"窗口        {meta['report_window']}")
    print(f"规模        用例 {meta['total_cases']} / 步骤 {meta['total_steps']} / 断言 {meta['total_assertions']}")
    print(f"断言分布    " + "  ".join(f"{k}={v}" for k, v in stats["status"].items()))
    print(f"可执行      {stats['runnable']} 条（runner 直接求值）")
    if stats["blocking_unsupported"]:
        print(f"需扩展      {stats['blocking_unsupported']} 条（非跳过，但 runner 无对应类型 → advisory）")
        for k, v in sorted(stats["unsupported"].items()):
            print(f"            - {k}: {v}")
    if stats["unsupported_optional"]:
        print(f"跳过用例断言 {stats['unsupported_optional']} 条（报告本就跳过，不影响判定）")
    print(f"模版组      " + " | ".join(
        f"{t['name']}({t['constraint'] or '-'})×{len(t['case_nos'])}" for t in doc["templates"]))
    if doc["comparison"]:
        for g in doc["comparison"]:
            print(f"比较组      {g['name']} · {len(g['rules'])} 条规则")

    bad = [] if args.no_self_check else self_check(doc)
    if bad:
        print("-" * 78)
        print(f"[自检] 发现 {len(bad)} 个问题：")
        for b in bad[:30]:
            print(f"  - {b}")
    elif not args.no_self_check:
        print(f"[自检] PASS（kind/path/needle/expr 完整性）")

    if args.out and args.out != "-" and not args.summary_only:
        op = Path(args.out)
        if not op.is_absolute():
            op = Path.cwd() / op
        op.parent.mkdir(parents=True, exist_ok=True)
        op.write_text(json.dumps(doc, ensure_ascii=False, indent=2), encoding="utf-8")
        size = op.stat().st_size
        print("-" * 78)
        print(f"[输出] {op}  ({size:,} bytes)")
    print("=" * 78)

    # 提取缺陷 = 真的没提出来（正则没跟上报告改版）；与「runner 没这个断言类型」是两件事。
    # 只有前者值得 --strict 拦下 —— 后者是可枚举的能力边界，已在上面「需扩展」里报过数。
    defects = [
        (c["no"], s["step"], a["kind"], a["parse_error"])
        for c in doc["cases"] for s in c["steps"] for a in s["asserts"]
        if a.get("parse_error") and a["parse_error"].startswith(PARSE_DEFECT_PREFIXES)
    ]
    if defects:
        print("-" * 78)
        print(f"[提取缺陷] {len(defects)} 条（正则没跟上，需要修脚本）")
        for no, step, kind, err in defects[:20]:
            print(f"  - #{no}/第{step}步 {kind}: {err}")

    if args.strict and (bad or defects):
        return 3
    return 0


if __name__ == "__main__":
    sys.exit(main())
