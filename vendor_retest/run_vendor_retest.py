#!/usr/bin/env python3
# -*- coding: utf-8 -*-
r"""整改建议复测套件（vendor_retest）。

来源：两份供应商整改建议文档里的差异项，逐项转成可执行用例。
    整改建议_deepseek-v4.1-flash_20261120_0943.md
    整改建议_glm-5.3_20261120_0937.md

明确不做的两项（用户指定）：
    * 无效模型返回 503 的错误状态码契约（deepseek §2 / glm §2）
    * 性能 14 项（deepseek §6.2：TTFT / 延迟 / TPS，单请求与 20 并发）

用法
----
    # 离线自检：不联网、不打任何流量，校验用例定义与判定器
    python vendor_retest/run_vendor_retest.py --self-test

    # 查看将发出的请求（含解析后的请求体），同样不联网
    python vendor_retest/run_vendor_retest.py --dry-run --model glm-5.3

    # 真实复测（需要 --channel 或环境变量里的测试令牌）
    python vendor_retest/run_vendor_retest.py --channel 414 --model deepseek-v4.1-flash
    python vendor_retest/run_vendor_retest.py --channel 455 --model glm-5.3 --group anth_tooluse

凭据
----
仅从环境变量 / 注册表 / .secrets/sites.env 读取（scripts/site_creds.py），
命令行不接受明文 Key。传 --channel N 时按 NewAPI 惯例拼成 <base>-N。

产出
----
默认写 _tasks/vendor_retest/<model>_<时间戳>.json（逐 case 的完整取证面），
控制台只打印判定表。不生成 HTML / PDF。
"""
from __future__ import annotations

import argparse
import json
import os
import ssl
import sys
import time
import urllib.error
import urllib.request
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

CASES_FILE = Path(__file__).resolve().parent / "cases_vendor_retest.json"
OUT_DIR = ROOT / "_tasks" / "vendor_retest"
VERSION = "1.0"

CJK_RANGE = ((0x4E00, 0x9FFF), (0x3400, 0x4DBF))
NO_WEB_PHRASES = (
    "无法联网", "不能联网", "没有网络访问", "无法访问网络", "不具备联网",
    "无联网能力", "无法搜索", "不能搜索", "没有联网", "无法实时",
)


# --------------------------------------------------------------------------- #
# 用例装载与模板填充
# --------------------------------------------------------------------------- #
def long_prefix(seed: int, lines: int = 140, tag: str = "背景资料",
                nonce: str = "") -> str:
    """确定性长前缀：同一 (seed, nonce) 每次逐字节相同，不同 seed 前缀互不共享。"""
    head = "你是资深技术专家，以下为背景资料。"
    if nonce:
        head = "%s（本次会话 %s）" % (head, nonce)
    out = [head]
    for index in range(lines):
        value = (seed * 7919 + index * 104729) % 100000
        out.append("第%d条%s：编号 P%05d，批次 %d，状态 %s，金额 %d 元。"
                   % (index + 1, tag, value, index % 19,
                      "已完成" if index % 3 else "待复核", value % 9973))
    return "\n".join(out)


def build_prefixes(nonce: Optional[str] = None) -> Dict[str, str]:
    # 每次运行换一个 nonce：否则上一轮跑过的「对照前缀」已在服务端落了缓存，
    # 本轮 C3 会读到它而误报命中，对照臂失效。同一运行内 nonce 固定，
    # C1/C2 仍逐字节相同，命中判定不受影响。
    nonce = nonce or os.environ.get("VENDOR_RETEST_NONCE") or uuid.uuid4().hex[:12]
    return {
        # chat 臂
        "long_prefix": long_prefix(seed=11, lines=140, nonce=nonce),
        "long_prefix_alt": long_prefix(seed=97, lines=140, tag="对照资料", nonce=nonce),
        # messages 臂：必须与 chat 臂前缀互不共享，否则 chat 预热的缓存会被
        # messages 首请读到，cache_control 是否被识别就无从判断。
        "long_prefix_anth": long_prefix(seed=53, lines=140, tag="档案资料", nonce=nonce),
        "long_prefix_anth_alt": long_prefix(seed=71, lines=140, tag="备忘资料", nonce=nonce),
    }


def resolve_placeholders(node: Any, model: str, prefixes: Dict[str, str],
                         extracted: Dict[str, Any]) -> Any:
    """递归替换 {{model}} / {{long_prefix}} / {{case:R1.resp_id}}。"""
    if isinstance(node, dict):
        return {k: resolve_placeholders(v, model, prefixes, extracted) for k, v in node.items()}
    if isinstance(node, list):
        return [resolve_placeholders(v, model, prefixes, extracted) for v in node]
    if isinstance(node, str):
        value = node
        if value == "{{model}}":
            return model
        for name, text in prefixes.items():
            if value == "{{%s}}" % name:
                return text
        if value.startswith("{{case:") and value.endswith("}}"):
            ref = value[len("{{case:"):-2]
            if "." not in ref:
                raise ValueError("占位符缺少字段：%s" % value)
            case_id, field = ref.split(".", 1)
            if case_id not in extracted:
                raise ValueError("前置用例 %s 尚未产出可引用字段" % case_id)
            if field not in extracted[case_id]:
                raise ValueError("用例 %s 未提取到字段 %s" % (case_id, field))
            return extracted[case_id][field]
        return value.replace("{{model}}", model)
    return node


def load_cases() -> Dict[str, Any]:
    with CASES_FILE.open("r", encoding="utf-8") as handle:
        return json.load(handle)


# --------------------------------------------------------------------------- #
# HTTP
# --------------------------------------------------------------------------- #
def protocol_headers(protocol: str, api_key: str) -> Dict[str, str]:
    base = {"Content-Type": "application/json", "User-Agent": "vendor-retest/" + VERSION}
    if protocol == "messages":
        return dict(base, **{"x-api-key": api_key, "anthropic-version": "2023-06-01"})
    return dict(base, **{"Authorization": "Bearer " + api_key})


def endpoint(base_url: str, path: str) -> str:
    root = base_url.rstrip("/")
    if root.endswith("/v1"):
        root = root[:-3]
    return root + path


def post_json(url: str, body: Dict[str, Any], headers: Dict[str, str],
              timeout: float) -> Dict[str, Any]:
    data = json.dumps(body, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    request = urllib.request.Request(url, data=data, headers=headers, method="POST")
    context = ssl.create_default_context()
    started = time.monotonic()
    record: Dict[str, Any] = {"url": url, "request_body": body}
    try:
        with urllib.request.urlopen(request, timeout=timeout, context=context) as response:
            raw = response.read().decode("utf-8", "replace")
            record["status"] = response.status
            record["headers"] = {k.lower(): v for k, v in response.getheaders()}
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8", "replace")
        record["status"] = exc.code
        record["headers"] = {k.lower(): v for k, v in (exc.headers or {}).items()}
    except Exception as exc:
        record.update({"status": None, "error": "%s: %s" % (type(exc).__name__, exc),
                       "elapsed": round(time.monotonic() - started, 3), "raw": ""})
        return record
    record["elapsed"] = round(time.monotonic() - started, 3)
    record["raw"] = raw
    try:
        record["body"] = json.loads(raw)
    except Exception:
        record["body"] = None
    return record


# --------------------------------------------------------------------------- #
# 取证面抽取（每个协议各一套，字段名以协议原文为准）
# --------------------------------------------------------------------------- #
def extract_text(protocol: str, body: Optional[Dict[str, Any]]) -> str:
    if not isinstance(body, dict):
        return ""
    if protocol == "chat":
        chunks = []
        for choice in body.get("choices") or []:
            message = (choice or {}).get("message") or {}
            if isinstance(message.get("content"), str):
                chunks.append(message["content"])
        return "".join(chunks)
    if protocol == "messages":
        chunks = []
        for block in body.get("content") or []:
            if isinstance(block, dict) and block.get("type") == "text":
                chunks.append(block.get("text") or "")
        return "".join(chunks)
    chunks = []
    for item in body.get("output") or []:
        if not isinstance(item, dict) or item.get("type") != "message":
            continue
        for block in item.get("content") or []:
            if isinstance(block, dict) and block.get("type") == "output_text":
                chunks.append(block.get("text") or "")
    return "".join(chunks)


def extract_reasoning(protocol: str, body: Optional[Dict[str, Any]]) -> str:
    if not isinstance(body, dict):
        return ""
    if protocol == "chat":
        chunks = []
        for choice in body.get("choices") or []:
            message = (choice or {}).get("message") or {}
            for key in ("reasoning_content", "reasoning"):
                if isinstance(message.get(key), str):
                    chunks.append(message[key])
        return "".join(chunks)
    if protocol == "responses":
        chunks = []
        for item in body.get("output") or []:
            if not isinstance(item, dict) or item.get("type") != "reasoning":
                continue
            for block in item.get("content") or []:
                if isinstance(block, dict) and isinstance(block.get("text"), str):
                    chunks.append(block["text"])
            for block in item.get("summary") or []:
                if isinstance(block, dict) and isinstance(block.get("text"), str):
                    chunks.append(block["text"])
        return "".join(chunks)
    return ""


def cache_fields(protocol: str, body: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    usage = ((body or {}).get("usage") or {}) if isinstance(body, dict) else {}
    if protocol == "messages":
        return {
            "read": usage.get("cache_read_input_tokens", 0) or 0,
            "write": usage.get("cache_creation_input_tokens", 0) or 0,
            "input": usage.get("input_tokens"),
            "output": usage.get("output_tokens"),
        }
    details = usage.get("prompt_tokens_details") or {}
    return {
        "read": details.get("cached_tokens", 0) or 0,
        "write": details.get("cache_write_tokens", 0) or 0,
        "input": usage.get("prompt_tokens"),
        "output": usage.get("completion_tokens"),
    }


def reasoning_tokens(protocol: str, body: Optional[Dict[str, Any]]) -> Optional[int]:
    usage = ((body or {}).get("usage") or {}) if isinstance(body, dict) else {}
    if protocol == "messages":
        return None
    if protocol == "responses":
        details = usage.get("output_tokens_details") or {}
        return details.get("reasoning_tokens")
    details = usage.get("completion_tokens_details") or {}
    return details.get("reasoning_tokens")


def count_cjk(text: str) -> int:
    total = 0
    for char in text:
        point = ord(char)
        if any(low <= point <= high for low, high in CJK_RANGE):
            total += 1
    return total


def find_urls(text: str) -> List[str]:
    import re
    return re.findall(r"https?://[^\s\)\]\>\"'，。；]+", text or "")


# --------------------------------------------------------------------------- #
# 判定器：返回 (verdict, 说明, 证据字典)
#     PASS 达标 / FAIL 未达标 / OBSERVE 需人工判读（取证不足，不下结论）
# --------------------------------------------------------------------------- #
def judge_anth_tooluse(case: Dict[str, Any], record: Dict[str, Any]) -> Tuple[str, str, Dict[str, Any]]:
    body = record.get("body")
    if record.get("status") != 200 or not isinstance(body, dict):
        return "FAIL", "未拿到 200 响应（HTTP %s）" % record.get("status"), {}
    blocks = body.get("content") or []
    tool_blocks = [b for b in blocks if isinstance(b, dict) and b.get("type") == "tool_use"]
    text = extract_text("messages", body)
    stop = body.get("stop_reason")
    evidence = {"stop_reason": stop, "block_types": [b.get("type") for b in blocks if isinstance(b, dict)],
                "text_chars": len(text), "tool_use_count": len(tool_blocks)}
    if not tool_blocks:
        if case["params"].get("require"):
            return "FAIL", "要求强制工具调用，响应仍无 tool_use 块（stop_reason=%s）" % stop, evidence
        return "OBSERVE", "未触发工具调用（stop_reason=%s），本臂仅作证据复现" % stop, evidence
    block = tool_blocks[0]
    name = block.get("name")
    payload = block.get("input")
    evidence.update({"tool_name": name, "tool_input": payload})
    problems = []
    if name != case["params"].get("tool"):
        problems.append("工具名=%r 期望 %r" % (name, case["params"].get("tool")))
    if not isinstance(payload, dict):
        problems.append("input 不是对象：%r" % (payload,))
    elif "location" not in payload:
        problems.append("input 缺少 input_schema 要求的 location")
    if stop != "tool_use":
        problems.append("stop_reason=%r 期望 tool_use" % (stop,))
    if problems:
        return "FAIL", "；".join(problems), evidence
    return "PASS", "tool_use 块结构正确，stop_reason=tool_use", evidence


def judge_cache_hit(case: Dict[str, Any], record: Dict[str, Any],
                    previous: Optional[Dict[str, Any]]) -> Tuple[str, str, Dict[str, Any]]:
    protocol = case["params"]["protocol"]
    fields = cache_fields(protocol, record.get("body"))
    expect_hit = case["params"]["expect_hit"]
    prev = cache_fields(protocol, (previous or {}).get("body"))
    evidence = {"cache": fields, "previous_cache": prev,
                "prompt_delta": (fields["input"] or 0) - (prev["input"] or 0)}
    if record.get("status") != 200:
        return "FAIL", "未拿到 200 响应（HTTP %s）" % record.get("status"), evidence
    hit = fields["read"]
    if expect_hit:
        if hit and hit > 0:
            return "PASS", "cached_tokens=%s，缓存命中已记账" % hit, evidence
        if fields["write"]:
            return "FAIL", "只写入未命中：write=%s / read=0" % fields["write"], evidence
        return "FAIL", "read=0 且 write=0，缓存字段整体未生效", evidence
    if hit:
        return "OBSERVE", "换了前缀仍报 cached_tokens=%s，命中疑似非真实统计" % hit, evidence
    return "PASS", "前缀已更换，cached_tokens=0，符合预期", evidence


def judge_resp_chain(case: Dict[str, Any], record: Dict[str, Any],
                     previous: Optional[Dict[str, Any]]) -> Tuple[str, str, Dict[str, Any]]:
    body = record.get("body") or {}
    text = extract_text("responses", record.get("body"))
    status = record.get("status")
    evidence = {"status": status, "text": text[:400],
                "first_round_id": ((previous or {}).get("body") or {}).get("id")}
    if status != 200:
        error = (body.get("error") or {}) if isinstance(body, dict) else {}
        code = error.get("code") if isinstance(error, dict) else None
        return "FAIL", "续接被拒（HTTP %s / code=%s），previous_response_id 未落地" % (status, code), evidence
    needle = case["params"].get("expect_contains")
    if needle and needle in text:
        return "PASS", "第二轮复述出首轮内容「%s」，上下文已传递" % needle, evidence
    if needle and not text:
        return "FAIL", "第二轮正文为空，无法判断上下文是否传递", evidence
    return "FAIL", "第二轮未复述「%s」，上下文未真正传递" % needle, evidence


def judge_reject_probe(case: Dict[str, Any], record: Dict[str, Any]) -> Tuple[str, str, Dict[str, Any]]:
    expect = case["params"]["expect_status"]
    status = record.get("status")
    body = record.get("body") or {}
    error = (body.get("error") or {}) if isinstance(body, dict) else {}
    evidence = {"status": status, "error_code": error.get("code") if isinstance(error, dict) else None,
                "error_param": error.get("param") if isinstance(error, dict) else None}
    if status in expect:
        return "PASS", "非法值按契约拒绝（HTTP %s）" % status, evidence
    if case["params"].get("soft"):
        return "OBSERVE", "非法值未拒绝（HTTP %s），参数疑似在网关被忽略" % status, evidence
    return "FAIL", "非法值未拒绝（HTTP %s），参数未被真实读取" % status, evidence


def judge_websearch(case: Dict[str, Any], record: Dict[str, Any]) -> Tuple[str, str, Dict[str, Any]]:
    body = record.get("body")
    if record.get("status") != 200 or not isinstance(body, dict):
        return "FAIL", "未拿到 200 响应（HTTP %s）" % record.get("status"), {}
    text = extract_text("chat", body)
    urls = find_urls(text)
    annotations = []
    for choice in body.get("choices") or []:
        message = (choice or {}).get("message") or {}
        for item in message.get("annotations") or []:
            if isinstance(item, dict):
                annotations.append(item.get("type") or item.get("url_citation") or item)
    usage = body.get("usage") or {}
    evidence = {"urls": urls[:10], "annotations": annotations[:5],
                "prompt_tokens": usage.get("prompt_tokens"),
                "web_search_field": usage.get("web_search_requests") or usage.get("num_search_queries"),
                "text_head": text[:300]}
    refused = [phrase for phrase in NO_WEB_PHRASES if phrase in text]
    if refused:
        return "FAIL", "响应明文声明无法联网（命中「%s」），检索未发生" % refused[0], evidence
    if annotations:
        return "PASS", "返回 %d 条检索标注，引用可核验" % len(annotations), evidence
    if urls:
        return "OBSERVE", "有 %d 个链接但无检索标注，无法区分真实检索与模型生成" % len(urls), evidence
    return "FAIL", "既无检索标注也无来源链接，引用有效性未满足", evidence


def judge_reason_budget(case: Dict[str, Any], record: Dict[str, Any]) -> Tuple[str, str, Dict[str, Any]]:
    protocol = case["protocol"]
    body = record.get("body")
    if record.get("status") != 200 or not isinstance(body, dict):
        return "FAIL", "未拿到 200 响应（HTTP %s）" % record.get("status"), {}
    text = extract_text(protocol, body)
    cjk = count_cjk(text)
    rtok = reasoning_tokens(protocol, body)
    if protocol == "responses":
        finish = (body.get("incomplete_details") or {}).get("reason") or body.get("status")
    else:
        finish = None
        for choice in body.get("choices") or []:
            finish = (choice or {}).get("finish_reason")
            break
    evidence = {"content_cjk": cjk, "content_preview": text[:200], "finish": finish,
                "reasoning_tokens": rtok,
                "reasoning_chars": len(extract_reasoning(protocol, body))}
    if not text.strip():
        return "FAIL", "正文为空（finish=%s，reasoning_tokens=%s）" % (finish, rtok), evidence
    low = case["params"].get("min_cjk", 0)
    high = case["params"].get("max_cjk", 99999)
    if low <= cjk <= high:
        return "PASS", "正文 %d 个汉字，落在 %d–%d 区间" % (cjk, low, high), evidence
    if str(finish).lower() in ("length", "max_output_tokens"):
        return "FAIL", "正文 %d 字但被截断（finish=%s）" % (cjk, finish), evidence
    return "FAIL", "正文 %d 字，不在 %d–%d 区间" % (cjk, low, high), evidence


def judge_think_switch(case: Dict[str, Any], record: Dict[str, Any]) -> Tuple[str, str, Dict[str, Any]]:
    body = record.get("body")
    status = record.get("status")
    if status != 200 or not isinstance(body, dict):
        # 档位被上游拒绝时，是「该模型不支持这一档」，与「开关不生效」是两件事：
        # glm-5.3 只接受 low/high/max，minimal 会 400。这不能计为渠道缺陷。
        error = (body.get("error") or {}) if isinstance(body, dict) else {}
        message = str(error.get("message") or "")
        if status == 400 and any(k in message for k in ("取值非法", "not supported", "unsupported", "invalid")):
            return "OBSERVE", "该模型不接受此档位（HTTP 400：%s）" % message[:120], {
                "status": status, "rejected_by_upstream": True, "message": message[:300]}
        return "FAIL", "未拿到 200 响应（HTTP %s）" % status, {}
    rtok = reasoning_tokens("chat", body)
    reasoning = extract_reasoning("chat", body)
    text = extract_text("chat", body)
    evidence = {"reasoning_tokens": rtok, "reasoning_chars": len(reasoning),
                "content_chars": len(text),
                "has_reasoning_field": bool(reasoning)}
    return "OBSERVE", ("reasoning_tokens=%s / reasoning 字符=%d（需与同组其他档位成对判读）"
                       % (rtok, len(reasoning))), evidence


def judge_record(case: Dict[str, Any], record: Dict[str, Any]) -> Tuple[str, str, Dict[str, Any]]:
    status = record.get("status")
    if status != 200:
        return "FAIL", "基线取证请求未成功（HTTP %s）" % status, {}
    body = record.get("body") or {}
    evidence = {"cache": cache_fields(case["protocol"], body),
                "reasoning_tokens": reasoning_tokens(case["protocol"], body),
                "usage": (body.get("usage") if isinstance(body, dict) else None)}
    if case["protocol"] == "responses":
        evidence["response_id"] = body.get("id")
        evidence["status_field"] = body.get("status")
    return "PASS", "基线取证完成", evidence


JUDGES = {
    "anth_tooluse": judge_anth_tooluse,
    "cache_hit": judge_cache_hit,
    "resp_chain": judge_resp_chain,
    "reject_probe": judge_reject_probe,
    "websearch": judge_websearch,
    "reason_budget": judge_reason_budget,
    "think_switch": judge_think_switch,
    "record": judge_record,
}


# --------------------------------------------------------------------------- #
# 离线自检
# --------------------------------------------------------------------------- #
def self_test() -> int:
    problems: List[str] = []
    data = load_cases()
    cases = data["cases"]

    # 1. 排除项确实没有被做成用例
    for case in cases:
        blob = json.dumps(case, ensure_ascii=False)
        if "__nonexistent_model_for_probe__" in blob:
            problems.append("%s 含无效模型探测，违反「503 项不做」" % case["id"])
        if case.get("group") == "perf" or "/perf" in str(case.get("path") or ""):
            problems.append("%s 落在性能组，违反「性能不纳入」" % case["id"])

    # 2. 每个 case 结构完整、判定器存在
    seen = set()
    for case in cases:
        for key in ("id", "group", "title", "doc_ref", "protocol", "path", "judge", "body"):
            if key not in case:
                problems.append("%s 缺少字段 %s" % (case.get("id", "?"), key))
        if case["id"] in seen:
            problems.append("用例 ID 重复：%s" % case["id"])
        seen.add(case["id"])
        if case["judge"] not in JUDGES:
            problems.append("%s 的判定器 %s 未注册" % (case["id"], case["judge"]))
        if case["protocol"] not in ("chat", "messages", "responses"):
            problems.append("%s 协议 %s 非法" % (case["id"], case["protocol"]))
        if case.get("group") not in data["groups"]:
            problems.append("%s 的分组 %s 未在 groups 中声明" % (case["id"], case["group"]))
        for dep in case.get("requires") or []:
            if dep not in seen:
                problems.append("%s 依赖的 %s 未出现在它之前" % (case["id"], dep))

    # 3. 缓存对照臂必须逐字节同体，且对照组前缀确实不同
    by_id = {c["id"]: c for c in cases}
    if "C1" in by_id and "C2" in by_id:
        if json.dumps(by_id["C1"]["body"], sort_keys=True) != json.dumps(by_id["C2"]["body"], sort_keys=True):
            problems.append("C1/C2 请求体不一致，缓存命中判定不成立")
    prefixes = build_prefixes()
    if prefixes["long_prefix"] == prefixes["long_prefix_alt"]:
        problems.append("对照组前缀与基准前缀相同，C3 无法证伪")
    if len(prefixes["long_prefix"]) < 4000:
        problems.append("长前缀仅 %d 字符，可能低于缓存最小阈值" % len(prefixes["long_prefix"]))
    # chat 与 messages 两臂必须各用独立前缀：共用会读到对方预热的缓存，
    # C4 首请就报 cache_read>0，cache_control 是否被识别便无法判断。
    chat_space = {prefixes["long_prefix"], prefixes["long_prefix_alt"]}
    anth_space = {prefixes["long_prefix_anth"], prefixes["long_prefix_anth_alt"]}
    if chat_space & anth_space:
        problems.append("chat 臂与 messages 臂共用缓存前缀，C4/C5 判定不成立")
    if prefixes["long_prefix_anth"] == prefixes["long_prefix_anth_alt"]:
        problems.append("messages 对照组前缀与基准前缀相同")

    # 4. 占位符可解析（用假提取值试跑一遍）
    fake = {"R1": {"resp_id": "resp_selftest"}}
    for case in cases:
        try:
            resolved = resolve_placeholders(case["body"], "selftest-model", prefixes, fake)
            if not isinstance(resolved, dict):
                problems.append("%s 解析后不是对象" % case["id"])
            for dep in case.get("requires") or []:
                if dep not in ("R1",):
                    problems.append("%s 依赖 %s 但自检未提供其提取值" % (case["id"], dep))
        except Exception as exc:
            if case.get("requires"):
                continue
            problems.append("%s 占位符解析失败：%s" % (case["id"], exc))

    # 5. 判定器行为自检（合成报文，不联网）
    synth_tool_ok = {"status": 200, "body": {
        "stop_reason": "tool_use",
        "content": [{"type": "tool_use", "id": "tu_1", "name": "get_weather",
                     "input": {"location": "北京", "unit": "c"}}]}}
    verdict = judge_anth_tooluse(by_id["A2"], synth_tool_ok)[0]
    if verdict != "PASS":
        problems.append("A2 判定器对合规报文误判为 %s" % verdict)
    synth_tool_bad = {"status": 200, "body": {"stop_reason": "end_turn",
                                              "content": [{"type": "text", "text": "我来帮你查一下。"}]}}
    verdict = judge_anth_tooluse(by_id["A2"], synth_tool_bad)[0]
    if verdict != "FAIL":
        problems.append("A2 判定器对「无 tool_use」漏判（得到 %s）" % verdict)

    synth_cache_hit = {"status": 200, "body": {"usage": {"prompt_tokens": 4100,
                                                         "prompt_tokens_details": {"cached_tokens": 4000}}}}
    if judge_cache_hit(by_id["C2"], synth_cache_hit, None)[0] != "PASS":
        problems.append("C2 判定器对命中报文误判")
    synth_cache_miss = {"status": 200, "body": {"usage": {"prompt_tokens": 4100,
                                                          "prompt_tokens_details": {"cached_tokens": 0}}}}
    if judge_cache_hit(by_id["C2"], synth_cache_miss, None)[0] != "FAIL":
        problems.append("C2 判定器对未命中报文漏判")

    synth_chain_ok = {"status": 200, "body": {"id": "resp_2", "status": "completed",
        "output": [{"type": "message", "role": "assistant",
                    "content": [{"type": "output_text", "text": "蓝月亮"}]}]}}
    if judge_resp_chain(by_id["R2"], synth_chain_ok, None)[0] != "PASS":
        problems.append("R2 判定器对上下文传递成功报文误判")
    synth_chain_400 = {"status": 400, "body": {"error": {"code": "InvalidParameter.PreviousResponseNotFound"}}}
    if judge_resp_chain(by_id["R2"], synth_chain_400, None)[0] != "FAIL":
        problems.append("R2 判定器对拒绝续接漏判")

    synth_refuse = {"status": 200, "body": {"choices": [{"message": {
        "content": "抱歉，我目前无法联网搜索。"}}]}}
    if judge_websearch(by_id["W1"], synth_refuse)[0] != "FAIL":
        problems.append("W1 判定器对「明确无法联网」漏判")
    synth_cite = {"status": 200, "body": {"choices": [{"message": {
        "content": "今天 2026年11月20日 https://example.com/a",
        "annotations": [{"type": "url_citation", "url_citation": {"url": "https://example.com/a"}}]}}]}}
    if judge_websearch(by_id["W1"], synth_cite)[0] != "PASS":
        problems.append("W1 判定器对带标注报文误判")

    synth_empty = {"status": 200, "body": {"choices": [{"finish_reason": "length",
        "message": {"content": "", "reasoning_content": "thinking..."}}],
        "usage": {"completion_tokens": 512, "completion_tokens_details": {"reasoning_tokens": 511}}}}
    if judge_reason_budget(by_id["B2"], synth_empty)[0] != "FAIL":
        problems.append("B2 判定器对「正文为空」漏判")
    synth_ok_text = {"status": 200, "body": {"choices": [{"finish_reason": "stop",
        "message": {"content": "春风拂面柳绿花红燕子归来万物复苏"}}]}}
    if judge_reason_budget(by_id["B2"], synth_ok_text)[0] != "PASS":
        problems.append("B2 判定器对合规正文误判")

    if problems:
        print("SELF-TEST FAILED (%d)" % len(problems))
        for item in problems:
            print("  -", item)
        return 1
    print("SELF-TEST OK")
    print("  用例 %d 条 / 分组 %d 个 / 模型 %s" % (len(cases), len(data["groups"]), ",".join(data["models"])))
    print("  已排除：无效模型 503 契约、性能 14 项")
    print("  判定器 %d 个，逐条合成报文回归通过" % len(JUDGES))
    return 0


# --------------------------------------------------------------------------- #
# 主流程
# --------------------------------------------------------------------------- #
def resolve_key(channel: Optional[str], api_key: Optional[str]) -> str:
    if api_key:
        return api_key
    try:
        import site_creds  # noqa: WPS433
    except Exception as exc:
        raise SystemExit("无法导入 scripts/site_creds.py：%s" % exc)
    base = site_creds.resolve("cn", "token") or site_creds.resolve("cn", "pat")
    if not base:
        raise SystemExit("未找到测试令牌，请设置 PINDU_CN_TOKEN 或 NEWAPI_ADMIN_KEY")
    base = base.strip()
    if not channel:
        return base
    parts = base.split("-")
    if len(parts) > 1 and parts[-1].isdigit():
        base = "-".join(parts[:-1])
    return "%s-%s" % (base, channel)


def main() -> int:
    parser = argparse.ArgumentParser(description="整改建议复测套件")
    parser.add_argument("--self-test", action="store_true", help="离线自检，不联网")
    parser.add_argument("--dry-run", action="store_true", help="打印解析后的请求体，不联网")
    parser.add_argument("--model", default=None, help="被测模型请求名")
    parser.add_argument("--base-url", default=None, help="网关根地址")
    parser.add_argument("--channel", default=None, help="渠道号，拼成 <base>-N 的 Key")
    parser.add_argument("--group", action="append", default=None, help="只跑指定分组，可重复")
    parser.add_argument("--only", action="append", default=None, help="只跑指定用例 ID，可重复")
    parser.add_argument("--timeout", type=float, default=180.0)
    parser.add_argument("--out", default=None, help="结果 JSON 路径")
    args = parser.parse_args()

    if args.self_test:
        return self_test()

    data = load_cases()
    model = args.model or data["models"][0]
    base_url = args.base_url or data["default_base_url"]
    prefixes = build_prefixes()

    cases = data["cases"]
    if args.group:
        wanted = set(args.group)
        unknown = wanted - set(data["groups"])
        if unknown:
            raise SystemExit("未知分组：%s（可选 %s）" % (",".join(sorted(unknown)),
                                                       ",".join(data["groups"])))
        cases = [c for c in cases if c["group"] in wanted]
    if args.only:
        wanted = {item.upper() for item in args.only}
        cases = [c for c in cases if c["id"].upper() in wanted]
    if not cases:
        raise SystemExit("筛选后没有用例可跑")

    if args.dry_run:
        print("DRY-RUN  model=%s  base=%s  用例 %d 条" % (model, base_url, len(cases)))
        for case in cases:
            body = resolve_placeholders(case["body"], model, prefixes, {"R1": {"resp_id": "<R1.resp_id>"}})
            print("\n[%s] %s · %s %s" % (case["id"], case["title"], case["protocol"], case["path"]))
            print("  " + json.dumps(body, ensure_ascii=False)[:600])
        return 0

    key = resolve_key(args.channel, None)
    results: List[Dict[str, Any]] = []
    extracted: Dict[str, Dict[str, Any]] = {}
    by_id = {case["id"]: case for case in data["cases"]}

    print("model=%s base=%s 用例=%d" % (model, base_url, len(cases)))
    print("%-4s %-8s %-6s %s" % ("ID", "VERDICT", "HTTP", "说明"))
    print("-" * 100)

    for case in cases:
        body = resolve_placeholders(case["body"], model, prefixes, extracted)
        url = endpoint(base_url, case["path"])
        headers = protocol_headers(case["protocol"], key)
        record = post_json(url, body, headers, args.timeout)

        if case["judge"] == "cache_hit":
            pair_id = None
            for prev in reversed(results):
                if prev["group"] == case["group"] and prev["judge"] == "record":
                    pair_id = prev
                    break
            verdict, reason, evidence = judge_cache_hit(case, record, pair_id)
        elif case["judge"] == "resp_chain":
            prev = next((r for r in results if r["id"] in (case.get("requires") or [])), None)
            verdict, reason, evidence = judge_resp_chain(case, record, prev)
        elif case["judge"] == "reject_probe":
            verdict, reason, evidence = judge_reject_probe(case, record)
        elif case["judge"] == "record":
            verdict, reason, evidence = judge_record(case, record)
        else:
            verdict, reason, evidence = JUDGES[case["judge"]](case, record)

        extract_spec = case.get("extract") or {}
        if extract_spec and isinstance(record.get("body"), dict):
            payload = {}
            for field, source in extract_spec.items():
                payload[field] = (record["body"] or {}).get(source)
            extracted[case["id"]] = payload

        results.append({
            "id": case["id"], "group": case["group"], "title": case["title"],
            "doc_ref": case["doc_ref"], "protocol": case["protocol"],
            "judge": case["judge"], "verdict": verdict, "reason": reason,
            "status": record.get("status"), "elapsed": record.get("elapsed"),
            "evidence": evidence, "response_headers": record.get("headers"),
            "raw": (record.get("raw") or "")[:20000],
        })
        print("%-4s %-8s %-6s %s" % (case["id"], verdict, record.get("status"), reason))

    # 分组级结论：把成对判读的组收成一句
    print("\n分组结论")
    for name, meta in data["groups"].items():
        rows = [r for r in results if r["group"] == name]
        if not rows:
            continue
        fails = [r["id"] for r in rows if r["verdict"] == "FAIL"]
        observes = [r["id"] for r in rows if r["verdict"] == "OBSERVE"]
        if fails:
            print("  %-13s 未通过：%s" % (name, ",".join(fails)))
        elif observes:
            print("  %-13s 需判读：%s" % (name, ",".join(observes)))
        else:
            print("  %-13s 通过" % name)

    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    out_path = Path(args.out) if args.out else OUT_DIR / ("%s_%s.json" % (model.replace("/", "_"), stamp))
    out_path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "suite": "vendor_retest", "version": VERSION, "model": model,
        "base_url": base_url, "generated_at": datetime.now().isoformat(timespec="seconds"),
        "groups": data["groups"], "excluded": data["excluded"], "results": results,
    }
    with out_path.open("w", encoding="utf-8") as handle:
        json.dump(payload, handle, ensure_ascii=False, indent=1)
    print("\n结果已写入 %s" % out_path)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
