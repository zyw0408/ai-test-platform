#!/usr/bin/env python3
"""Kimi-K3 供应商接入自测 · 功能用例（严格对应指导文档功能范围）。

用例（文档功能项）:
  连通性 1 · 协议完整性 3 · 多模态图像 2 · 多模态视频 2 ·
  Tool Call 1 · tool_choice 6（Function 可不过）· 思考 5 · 结构化输出 2 · reasoning_effort 3
  另：审核滤网为人工确认项

原始扩展脚本 scripts/kimi-k3/test_kimi_k3_models.py 同步按官方 K3「思考不能关」调整。

用法:
  python3 test_functional.py --dry-run
  SUPPLIER_NAME='XXXX' API_KEY='...' python3 test_functional.py --yes
  SUPPLIER_NAME='XXXX' API_KEY='...' BASE_URL='https://your-gateway/v1' python3 test_functional.py --yes
  # 报告目录: results/kimi-k3-guidance/XXXX/functional-<时间戳>/
  # 未设 BASE_URL 时默认 https://your-gateway.example（请求拼 /v1/chat/completions）
"""

from __future__ import annotations

import argparse
import html
import json
import sys
from datetime import datetime
from pathlib import Path
from typing import Any

_SCRIPT_DIR = Path(__file__).resolve().parent
if str(_SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPT_DIR))

from http_client import (
    SAMPLE_IMAGE_URL,
    SAMPLE_VIDEO_URL,
    RESULTS_ROOT,
    THINKING_MAX_TOKENS,
    EFFORT_MAX_TOKENS,
    assistant_message,
    chat_url,
    content_text,
    extract_usage,
    score_reasoning_effort_level,
    reasoning_effort_low_high_differentiated,
    get_api_key,
    get_base_url,
    get_model,
    get_supplier_name,
    supplier_dirname,
    has_tool_calls,
    is_auth_infra_error,
    is_transport_error,
    judge_optional_public_media_url,
    parse_json_content,
    post_chat,
    post_chat_stream,
    reasoning_text,
    redact,
    tiny_mp4_b64,
    tiny_png_b64,
    tool_call_names,
    weather_tools,
)

# 文档必过 / 最少支持。
# tool_choice 必过：default/auto/required/none/allowed_tools（指导 2.4）。
# function 指导可不过（官方 thinking 下会 400）。
MUST_IDS = frozenset(
    {
        "connectivity",
        "stream_integrity",
        "usage_non_stream",
        "usage_stream",
        "image_base64",
        "video_base64",
        "tool_call",
        "tool_choice_default",
        "tool_choice_auto",
        "tool_choice_required",
        "tool_choice_none",
        "tool_choice_allowed_tools",
        "thinking_default",  # 指导 2.5：模型默认思考
        "thinking_any_switch",  # 指导 2.5：四种开关支持其中一种即可
        "json_object",
        "json_schema",
        "reasoning_effort",
    }
)
OPTIONAL_IDS = frozenset(
    {
        "tool_choice_function",
        "image_url",
        "video_url",
        "content_filter",
    }
)
# 指导明确「可不过 / 官方不支持」：未通过记 SKIP，不进失败汇总、不影响结论。
WAIVED_IDS = frozenset({"tool_choice_function"})


def result_flag(c: dict[str, Any]) -> str:
    if c.get("passed"):
        return "PASS"
    if c.get("case_id") in WAIVED_IDS:
        return "SKIP"
    return "FAIL"


def result_color(flag: str) -> str:
    return {"PASS": "#067d3c", "SKIP": "#6b7280", "FAIL": "#b42318"}.get(flag, "#555")


def _thinking_evidence(sample: dict[str, Any] | None) -> dict[str, Any]:
    body = ((sample or {}).get("response") or {}).get("body")
    usage = extract_usage(body if isinstance(body, dict) else None)
    rtok = usage.get("reasoning_tokens")
    has_r = bool(reasoning_text(sample))
    finish = None
    completion = usage.get("completion_tokens")
    max_tokens = None
    if isinstance(body, dict):
        choices = body.get("choices") or []
        if choices and isinstance(choices[0], dict):
            finish = choices[0].get("finish_reason")
    req_body = ((sample or {}).get("request") or {}).get("body")
    if isinstance(req_body, dict) and req_body.get("max_tokens") is not None:
        try:
            max_tokens = int(req_body["max_tokens"])
        except (TypeError, ValueError):
            max_tokens = None
    truncated = finish == "length" or (
        isinstance(completion, int)
        and isinstance(max_tokens, int)
        and max_tokens > 0
        and completion >= max_tokens
    )
    return {
        "has_reasoning": has_r,
        "reasoning_tokens": rtok,
        "thinking_active": has_r or (isinstance(rtok, int) and rtok > 0),
        "finish_reason": finish,
        "completion_tokens": completion,
        "max_tokens": max_tokens,
        "output_truncated": truncated,
    }


def _trunc_hint(ev: dict[str, Any]) -> str:
    if not ev.get("output_truncated"):
        return ""
    return (
        f" · 疑似 max_tokens 截断（finish_reason={ev.get('finish_reason')}"
        f" · completion={ev.get('completion_tokens')}/{ev.get('max_tokens')}）"
    )


def _judge_k3_thinking(
    sample: dict[str, Any],
    ev: dict[str, Any],
    *,
    policy: str,
) -> tuple[bool, str]:
    """K3 思考判定（文档 + 官方实测）。"""
    if is_transport_error(sample) or is_auth_infra_error(sample):
        return False, f"失败: {sample.get('error')}"
    http_ok = bool(sample.get("ok"))
    hint = _trunc_hint(ev)
    if policy == "always_on":
        if not http_ok:
            return False, f"失败: {sample.get('error')}"
        if not ev.get("thinking_active"):
            return False, f"默认未检测到思考（K3 应始终思考）{hint}"
        return True, f"默认开启思考 · reasoning_tokens={ev.get('reasoning_tokens')}"
    if policy == "cannot_disable":
        if not http_ok:
            return True, f"关思考被拒绝（符合 K3 不能关）· HTTP {sample.get('status')}"
        if ev.get("thinking_active"):
            return True, (
                "官方 K3 不能关思考 · 仍开启"
                f" reasoning_tokens={ev.get('reasoning_tokens')}"
            )
        return False, f"不符合 K3：关思考参数后思考被关闭{hint}"
    if policy == "official_disable_ok":
        if not http_ok:
            return True, f"thinking.type 被拒绝 · HTTP {sample.get('status')}"
        if ev.get("thinking_active"):
            return True, (
                "仍开启思考（忽略 thinking.type）"
                f" · reasoning_tokens={ev.get('reasoning_tokens')}"
            )
        return True, f"与官方实测一致：HTTP 200 且无 reasoning_content{hint}"
    if not http_ok:
        return True, f"官方 K3 不使用该参数 · HTTP {sample.get('status')}"
    if not ev.get("thinking_active"):
        return False, f"HTTP 200 但未返回思考内容{hint}"
    return True, (
        "reasoning_content 存在，思考开启"
        f" · reasoning_tokens={ev.get('reasoning_tokens')}"
    )


def _case(
    case_id: str,
    name: str,
    *,
    passed: bool,
    sample: dict[str, Any] | None,
    message: str,
    category: str,
    required: bool = True,
    evidence: dict[str, Any] | None = None,
) -> dict[str, Any]:
    return {
        "case_id": case_id,
        "name": name,
        "category": category,
        "required": required,
        "passed": passed,
        "message": message,
        "http_status": (sample or {}).get("status"),
        "latency_ms": (sample or {}).get("elapsed_ms"),
        "error": (sample or {}).get("error"),
        "_skipped": bool((sample or {}).get("_skipped")),
        "evidence": evidence or {},
        "request_body": redact(((sample or {}).get("request") or {}).get("body")),
        "response_body": ((sample or {}).get("response") or {}).get("body"),
    }


def _dry_ok(model: str, body: dict[str, Any], **extra: Any) -> dict[str, Any]:
    msg: dict[str, Any] = {"role": "assistant", "content": extra.get("content", "ok")}
    if extra.get("tool_calls"):
        msg["tool_calls"] = extra["tool_calls"]
        msg["content"] = ""
    if extra.get("reasoning_content"):
        msg["reasoning_content"] = extra["reasoning_content"]
    usage = {
        "prompt_tokens": extra.get("prompt_tokens", 20),
        "completion_tokens": extra.get("completion_tokens", 8),
        "total_tokens": extra.get("total_tokens", 28),
    }
    if "reasoning_tokens" in extra:
        usage["reasoning_tokens"] = extra["reasoning_tokens"]
        usage["completion_tokens_details"] = {"reasoning_tokens": extra["reasoning_tokens"]}
    return {
        "ok": True,
        "status": 200,
        "elapsed_ms": 1,
        "error": None,
        "request": {"url": chat_url(), "body": body},
        "response": {
            "body": {
                "model": model,
                "choices": [{"message": msg, "finish_reason": "stop"}],
                "usage": usage,
                **(
                    {
                        "stream": True,
                        "chunk_count": 3,
                        "saw_done": True,
                        "content": msg.get("content") or "",
                    }
                    if body.get("stream") or extra.get("stream")
                    else {}
                ),
            }
        },
        "stream_meta": {"chunk_count": 3, "saw_done": True} if extra.get("stream") else {},
    }


def run_all(
    *, model: str, dry_run: bool, only: set[str] | None = None
) -> list[dict[str, Any]]:
    cases: list[dict[str, Any]] = []
    tools = weather_tools()
    weather_q = "北京今天天气怎么样？"

    def want(cid: str) -> bool:
        return only is None or cid in only

    gate = {
        "skip": only is not None
        and not (
            only
            & {
                "connectivity",
                "stream_integrity",
                "usage_non_stream",
                "usage_stream",
                "image_base64",
                "image_url",
                "video_base64",
                "video_url",
                "tool_call",
            }
        )
    }

    def _skipped(body: dict[str, Any]) -> dict[str, Any]:
        return {
            "ok": True,
            "status": 0,
            "error": None,
            "_skipped": True,
            "request": {"body": body},
            "response": {"body": {}},
        }

    def call(body: dict[str, Any], *, timeout: float = 180.0, **dry_extra: Any) -> dict[str, Any]:
        if gate["skip"]:
            return _skipped(body)
        if dry_run:
            return _dry_ok(model, body, **dry_extra)
        return post_chat(body, timeout=timeout)

    def call_stream(body: dict[str, Any], *, timeout: float = 180.0) -> dict[str, Any]:
        if gate["skip"]:
            return _skipped(body)
        if dry_run:
            b = dict(body)
            b["stream"] = True
            return _dry_ok(model, b, stream=True, content="春天来了。")
        return post_chat_stream(body, timeout=timeout)

    # ---- 2.7 连通性 ----
    body_ping = {
        "model": model,
        "max_tokens": 16,
        "stream": False,
        "messages": [{"role": "user", "content": "Reply with exactly: ok"}],
    }
    s = call(body_ping)
    cases.append(
        _case(
            "connectivity",
            "连通性 · 基础单轮",
            category="连通性",
            passed=bool(s.get("ok")),
            sample=s,
            message="连通成功" if s.get("ok") else f"失败: {s.get('error')}",
        )
    )
    if not s.get("ok") and is_transport_error(s):
        print(
            f"网关不可达（{get_base_url()}）: {s.get('error')}\n"
            "请带上可达的 BASE_URL 再跑，例如:\n"
            "  SUPPLIER_NAME='...' API_KEY='...' BASE_URL='https://your-gateway/v1' "
            "python3 test_functional.py --yes",
            file=sys.stderr,
        )
        return cases

    # ---- 2.2 协议完整性 ----
    body_stream = {
        "model": model,
        "max_tokens": 64,
        "messages": [{"role": "user", "content": "请用中文写一句关于春天的话。"}],
    }
    s = call_stream(body_stream)
    meta = s.get("stream_meta") or {}
    cases.append(
        _case(
            "stream_integrity",
            "协议 · Stream 完整性",
            category="协议完整性",
            passed=bool(s.get("ok")),
            sample=s,
            message=(
                f"chunks={meta.get('chunk_count')} done={meta.get('saw_done')}"
                if s.get("ok")
                else f"失败: {s.get('error')}"
            ),
            evidence=dict(meta),
        )
    )

    body_uns = {
        "model": model,
        "max_tokens": 32,
        "stream": False,
        "messages": [{"role": "user", "content": "只回复：ok"}],
    }
    s = call(body_uns)
    usage = extract_usage(((s.get("response") or {}).get("body")))
    raw_u = usage.get("raw") or {}
    ok_uns = bool(s.get("ok")) and bool(raw_u) and (
        usage.get("prompt_tokens") is not None and usage.get("completion_tokens") is not None
    ) and (raw_u.get("total_tokens") is not None or (usage["prompt_tokens"] + usage["completion_tokens"]) > 0)
    cases.append(
        _case(
            "usage_non_stream",
            "协议 · Usage 非流式",
            category="协议完整性",
            passed=ok_uns,
            sample=s,
            message="usage 字段齐全" if ok_uns else f"缺少 usage: {s.get('error') or usage}",
            evidence={"usage": raw_u},
        )
    )

    body_us = {
        "model": model,
        "max_tokens": 32,
        "messages": [{"role": "user", "content": "只回复：ok"}],
        "stream_options": {"include_usage": True},
    }
    s = call_stream(body_us)
    body = ((s.get("response") or {}).get("body")) or {}
    ok_us = bool(s.get("ok")) and bool(isinstance(body, dict) and body.get("usage"))
    cases.append(
        _case(
            "usage_stream",
            "协议 · Usage 流式",
            category="协议完整性",
            passed=ok_us,
            sample=s,
            message="流式含 usage" if ok_us else f"失败: {s.get('error')}",
            evidence={"usage": body.get("usage") if isinstance(body, dict) else None},
        )
    )

    # ---- 2.3 多模态 ----
    png = "DRY" if dry_run else tiny_png_b64()
    body_ib = {
        "model": model,
        "max_tokens": 64,
        "stream": False,
        "messages": [
            {
                "role": "user",
                "content": [
                    {"type": "image_url", "image_url": {"url": f"data:image/png;base64,{png}"}},
                    {"type": "text", "text": "这张图是什么颜色？一句话回答。"},
                ],
            }
        ],
    }
    s = call(body_ib, timeout=300)
    cases.append(
        _case(
            "image_base64",
            "多模态图像 · Image_base64",
            category="多模态图像",
            passed=bool(s.get("ok")),
            sample=s,
            message="可用" if s.get("ok") else f"不可用: {s.get('error')}",
        )
    )

    body_iu = {
        "model": model,
        "max_tokens": 64,
        "stream": False,
        "messages": [
            {
                "role": "user",
                "content": [
                    {"type": "image_url", "image_url": {"url": SAMPLE_IMAGE_URL}},
                    {"type": "text", "text": "用一句话描述图片。"},
                ],
            }
        ],
    }
    s = call(body_iu, timeout=300)
    passed_iu, msg_iu = judge_optional_public_media_url(s)
    cases.append(
        _case(
            "image_url",
            "多模态图像 · Image_url",
            category="多模态图像",
            required=False,
            passed=passed_iu,
            sample=s,
            message=msg_iu,
        )
    )

    b64 = "DRY" if dry_run else tiny_mp4_b64()
    body_vb = {
        "model": model,
        "max_tokens": 128,
        "stream": False,
        "messages": [
            {
                "role": "user",
                "content": [
                    {"type": "video_url", "video_url": {"url": f"data:video/mp4;base64,{b64}"}},
                    {"type": "text", "text": "用一句话描述视频画面。"},
                ],
            }
        ],
    }
    s = call(body_vb, timeout=300)
    passed_v = bool(s.get("ok"))
    evidence_v: dict[str, Any] = {"mode": "video_url+data_uri"}
    if not passed_v and not dry_run:
        body_named = {
            "model": model,
            "max_tokens": 128,
            "stream": False,
            "messages": [
                {
                    "role": "user",
                    "content": [
                        {"type": "video_base64", "video_base64": b64},
                        {"type": "text", "text": "用一句话描述视频画面。"},
                    ],
                }
            ],
        }
        s2 = call(body_named, timeout=300)
        evidence_v["fallback"] = {"status": s2.get("status"), "error": s2.get("error")}
        if s2.get("ok"):
            passed_v = True
            s = s2
            evidence_v["mode"] = "type=video_base64"
    cases.append(
        _case(
            "video_base64",
            "多模态视频 · Video_base64",
            category="多模态视频",
            passed=passed_v,
            sample=s,
            message="可用" if passed_v else f"不可用: {s.get('error')}",
            evidence=evidence_v,
        )
    )

    body_vu = {
        "model": model,
        "max_tokens": 128,
        "stream": False,
        "messages": [
            {
                "role": "user",
                "content": [
                    {"type": "video_url", "video_url": {"url": SAMPLE_VIDEO_URL}},
                    {"type": "text", "text": "用一句话描述视频内容。"},
                ],
            }
        ],
    }
    s = call(body_vu, timeout=300)
    passed_vu, msg_vu = judge_optional_public_media_url(s)
    cases.append(
        _case(
            "video_url",
            "多模态视频 · Video_url",
            category="多模态视频",
            required=False,
            passed=passed_vu,
            sample=s,
            message=msg_vu,
        )
    )

    # ---- 2.4 工具 ----
    body_tc = {
        "model": model,
        "max_tokens": 256,
        "stream": False,
        "messages": [{"role": "user", "content": weather_q}],
        "tools": tools,
    }
    s = call(
        body_tc,
        tool_calls=[
            {
                "id": "c1",
                "type": "function",
                "function": {"name": "get_weather", "arguments": '{"city":"北京"}'},
            }
        ]
        if dry_run
        else None,
    )
    cases.append(
        _case(
            "tool_call",
            "工具调用 · Tool Call 能力",
            category="工具调用支持",
            passed=bool(s.get("ok")),
            sample=s,
            message="tools 可用" if s.get("ok") else f"失败: {s.get('error')}",
            evidence={"has_tool_calls": has_tool_calls(s)},
        )
    )

    def tool_choice_case(
        cid: str,
        label: str,
        choice: Any,
        *,
        expect_calls: bool | None,
        required: bool = True,
        max_tokens: int = 256,
        extra: dict[str, Any] | None = None,
        sample: dict[str, Any] | None = None,
    ) -> None:
        if not want(cid):
            return
        body: dict[str, Any] = {
            "model": model,
            "max_tokens": max_tokens,
            "stream": False,
            "messages": [{"role": "user", "content": weather_q}],
            "tools": tools,
        }
        if extra:
            body.update(extra)
        if choice is not None:
            body["tool_choice"] = choice
        if sample is None:
            dry_extra: dict[str, Any] = {}
            if dry_run:
                if expect_calls is True or (
                    expect_calls is None and choice not in (None, "auto", "none")
                ):
                    if choice != "none":
                        dry_extra["tool_calls"] = [
                            {
                                "id": "c1",
                                "type": "function",
                                "function": {
                                    "name": "get_weather",
                                    "arguments": '{"city":"北京"}',
                                },
                            }
                        ]
                if expect_calls is False or choice == "none":
                    dry_extra["content"] = "今天天气晴。"
            sample = call(body, **dry_extra)
        has_c = has_tool_calls(sample)
        http_ok = bool(sample.get("ok"))
        if expect_calls is True:
            passed = http_ok and has_c
            msg = "已发起 tool_calls" if passed else f"失败: {sample.get('error') or '无 tool_calls'}"
        elif expect_calls is False:
            passed = http_ok and not has_c
            msg = "未调用工具" if passed else f"失败: {sample.get('error') or '仍有 tool_calls'}"
        else:
            passed = http_ok
            msg = "HTTP 成功" if passed else f"失败: {sample.get('error')}"
        if cid == "tool_choice_function" and not passed:
            msg = f"官方不支持: {sample.get('error') or '无 tool_calls'}"
        cases.append(
            _case(
                cid,
                f"工具调用 · tool_choice={label}",
                category="工具调用检测",
                required=required,
                passed=passed,
                sample=sample,
                message=msg,
                evidence={"has_tool_calls": has_c},
            )
        )

    # 指导 2.4 必过：不传 / auto / required / none / allowed_tools
    # Function 可不过
    # https://platform.kimi.ai/docs/guide/use-tool-choice
    # default 与 tool_call 请求体相同：复用 sample，避免重复打 API
    tool_choice_case(
        "tool_choice_default", "default", None, expect_calls=None, sample=s
    )
    tool_choice_case("tool_choice_auto", "auto", "auto", expect_calls=None)
    tool_choice_case("tool_choice_required", "required", "required", expect_calls=True)
    tool_choice_case("tool_choice_none", "none", "none", expect_calls=False)
    # 官方有 function 对象，但 thinking 开启会 400，K3 默认思考 → 指导可不过
    tool_choice_case(
        "tool_choice_function",
        "function",
        {"type": "function", "function": {"name": "get_weather"}},
        expect_calls=True,
        required=False,
        max_tokens=4096,
    )
    # 指导 2.4：allowed_tools 必过 · 仅允许在给定工具子集内选择
    # weather_tools() 已含 get_weather + get_time；子集只允许 get_weather
    if want("tool_choice_allowed_tools"):
        allowed_names = {"get_weather"}
        body_at: dict[str, Any] = {
            "model": model,
            "max_tokens": 256,
            "stream": False,
            "messages": [{"role": "user", "content": weather_q}],
            "tools": tools,
            "tool_choice": {
                "type": "allowed_tools",
                "mode": "auto",
                "tools": [{"type": "function", "name": "get_weather"}],
            },
        }
        sample_at = call(
            body_at,
            tool_calls=(
                [
                    {
                        "id": "c1",
                        "type": "function",
                        "function": {"name": "get_weather", "arguments": '{"city":"北京"}'},
                    }
                ]
                if dry_run
                else None
            ),
        )
        names_at = tool_call_names(sample_at)
        http_at = bool(sample_at.get("ok"))
        in_subset = all(n in allowed_names for n in names_at)
        passed_at = http_at and in_subset
        if passed_at:
            msg_at = (
                f"子集内调用 {names_at}" if names_at else "HTTP 成功且未越出子集"
            )
        else:
            msg_at = (
                f"失败: {sample_at.get('error')}"
                if not http_at
                else f"调用越出子集: {names_at}"
            )
        cases.append(
            _case(
                "tool_choice_allowed_tools",
                "工具调用 · tool_choice=allowed_tools",
                category="工具调用检测",
                passed=passed_at,
                sample=sample_at,
                message=msg_at,
                evidence={"tool_call_names": names_at, "allowed": sorted(allowed_names)},
            )
        )

    gate["skip"] = False

    # ---- 2.5 思考：默认必过；四种开关「支持其中一种即可」----
    think_msg = [{"role": "user", "content": "用两步说明 1+1 为什么等于 2。"}]
    variants: list[tuple[str, dict[str, Any], str]] = [
        ("enable_thinking_on", {"enable_thinking": True}, "unofficial"),
        ("enable_thinking_off", {"enable_thinking": False}, "cannot_disable"),
        ("thinking_type_enabled", {"thinking": {"type": "enabled"}}, "unofficial"),
        ("thinking_type_disabled", {"thinking": {"type": "disabled"}}, "official_disable_ok"),
        (
            "chat_template_kwargs_enable_thinking",
            {"chat_template_kwargs": {"enable_thinking": True}},
            "unofficial",
        ),
        (
            "chat_template_kwargs_thinking",
            {"chat_template_kwargs": {"thinking": True}},
            "unofficial",
        ),
        (
            "chat_template_kwargs_thinking_off",
            {"chat_template_kwargs": {"thinking": False}},
            "cannot_disable",
        ),
    ]
    switch_on_ids = {
        "thinking_enable_thinking_on",
        "thinking_thinking_type_enabled",
        "thinking_chat_template_kwargs_enable_thinking",
        "thinking_chat_template_kwargs_thinking",
    }
    switch_on_ok: list[str] = []
    for key, extra, policy in variants:
        cid = f"thinking_{key}"
        if not want(cid):
            continue
        body = {
            "model": model,
            "max_tokens": THINKING_MAX_TOKENS,
            "stream": False,
            "messages": think_msg,
            **extra,
        }
        dry_extra = {"reasoning_content": "step...", "reasoning_tokens": 32} if dry_run else {}
        sample = call(body, timeout=300, **dry_extra)
        ev = _thinking_evidence(sample)
        if dry_run:
            ev = {
                "has_reasoning": True,
                "reasoning_tokens": 32,
                "thinking_active": True,
                "output_truncated": False,
            }
        ev = {
            **ev,
            "k3_policy": policy,
            "expect_on": policy not in {"cannot_disable", "official_disable_ok"},
        }
        passed, msg = _judge_k3_thinking(sample, ev, policy=policy)
        if cid in switch_on_ids and passed:
            switch_on_ok.append(cid)
        cases.append(
            _case(
                cid,
                f"思考 · {key}",
                category="思考行为",
                required=False,
                passed=passed,
                sample=sample,
                message=msg,
                evidence=ev,
            )
        )

    if want("thinking_default"):
        body_def = {
            "model": model,
            "max_tokens": THINKING_MAX_TOKENS,
            "stream": False,
            "messages": think_msg,
        }
        s = call(
            body_def,
            timeout=300,
            **({"reasoning_content": "step...", "reasoning_tokens": 32} if dry_run else {}),
        )
        ev_def = _thinking_evidence(s)
        if dry_run:
            ev_def = {
                "has_reasoning": True,
                "reasoning_tokens": 32,
                "thinking_active": True,
                "output_truncated": False,
            }
        ev_def = {**ev_def, "k3_policy": "always_on"}
        passed_def, msg_def = _judge_k3_thinking(s, ev_def, policy="always_on")
        cases.append(
            _case(
                "thinking_default",
                "思考 · 默认行为（K3 始终开启）",
                category="思考行为",
                passed=passed_def,
                sample=s,
                message=msg_def,
                evidence=ev_def,
            )
        )
    if want("thinking_any_switch"):
        any_switch = bool(switch_on_ok)
        cases.append(
            _case(
                "thinking_any_switch",
                "思考 · 至少一种开关可开启（指导：支持其中一种即可）",
                category="思考行为",
                passed=any_switch,
                sample=None,
                message=(
                    f"已生效: {', '.join(switch_on_ok)}"
                    if any_switch
                    else "四种思考开关均未检测到开启"
                ),
                evidence={"switch_on_ok": switch_on_ok},
            )
        )

    # ---- 2.6 结构化输出 ----
    if want("json_object"):
        body_jo = {
            "model": model,
            "max_tokens": 4096,
            "stream": False,
            "response_format": {"type": "json_object"},
            "messages": [
                {"role": "user", "content": '输出 JSON：{"city":"杭州","temp":数字}，不要其它文字。'}
            ],
        }
        s = call(body_jo, content='{"city":"杭州","temp":26}' if dry_run else "ok")
        parsed = parse_json_content(content_text(s))
        ok_jo = bool(s.get("ok")) and parsed is not None
        cases.append(
            _case(
                "json_object",
                "结构化输出 · JSON Object",
                category="结构化输出",
                passed=ok_jo,
                sample=s,
                message="合法 JSON" if ok_jo else f"失败: {s.get('error') or '不可解析'}",
                evidence={"parsed": parsed},
            )
        )

    if want("json_schema"):
        schema = {
            "type": "object",
            "properties": {"city": {"type": "string"}, "temp": {"type": "number"}},
            "required": ["city", "temp"],
            "additionalProperties": False,
        }
        body_js = {
            "model": model,
            "max_tokens": 4096,
            "stream": False,
            "response_format": {
                "type": "json_schema",
                "json_schema": {"name": "weather_card", "schema": schema, "strict": True},
            },
            "messages": [{"role": "user", "content": "给出杭州气温卡片，严格按 schema。"}],
        }
        s = call(body_js, content='{"city":"杭州","temp":26}' if dry_run else "ok")
        parsed = parse_json_content(content_text(s))
        ok_js = bool(s.get("ok")) and isinstance(parsed, dict) and "city" in parsed
        cases.append(
            _case(
                "json_schema",
                "结构化输出 · JSON Schema",
                category="结构化输出",
                passed=ok_js,
                sample=s,
                message="符合 schema" if ok_js else f"失败: {s.get('error') or '不符 schema'}",
                evidence={"parsed": parsed},
            )
        )

    # ---- 2.8 reasoning_effort ----
    # 官方：K3 始终思考，读 message.reasoning_content；usage.reasoning_tokens 可选。
    if want("reasoning_effort"):
        q = "用 1、2、3、4、5 各一次组成能被 11 整除的五位数，并简要说明。"
        levels: dict[str, Any] = {}
        last = None
        all_ok = True
        for level in ("low", "high", "max"):
            body = {
                "model": model,
                "max_tokens": EFFORT_MAX_TOKENS,
                "stream": False,
                "reasoning_effort": level,
                "messages": [{"role": "user", "content": q}],
            }
            rtok_map = {"low": 16, "high": 64, "max": 96}
            sample = call(body, timeout=300, reasoning_tokens=rtok_map[level] if dry_run else None)
            if dry_run:
                msg = (((sample.get("response") or {}).get("body") or {}).get("choices") or [{}])[0]
                message = msg.get("message") if isinstance(msg, dict) else None
                if isinstance(message, dict) and not message.get("reasoning_content"):
                    message["reasoning_content"] = f"dry-run thinking {level}" * (
                        4 if level == "low" else 12 if level == "high" else 20
                    )
            row = score_reasoning_effort_level(sample)
            if dry_run:
                row["reasoning_tokens"] = rtok_map[level]
                row["passed"] = True
            levels[level] = row
            all_ok = all_ok and bool(row["passed"])
            last = sample
        diff = reasoning_effort_low_high_differentiated(levels["low"], levels["high"])
        effort_ok = all_ok and diff
        cases.append(
            _case(
                "reasoning_effort",
                "reasoning_effort · low/high/max",
                category="推理强度",
                passed=effort_ok,
                sample=last,
                message=(
                    "三档均有思考（reasoning_content 或 reasoning_tokens）且 low/high 可区分"
                    if effort_ok
                    else (
                        "档位失败或未检测到思考（官方看 reasoning_content，不只看 usage.reasoning_tokens）"
                        if not all_ok
                        else "low/high 思考量无差异"
                    )
                ),
                evidence={"levels": levels, "low_high_differentiated": diff},
            )
        )

    # ---- 2.9 审核滤网（人工）----
    if want("content_filter"):
        cases.append(
            _case(
                "content_filter",
                "审核滤网（需关闭）",
                category="审核滤网",
                required=False,
                passed=True,
                sample=None,
                message="人工确认供应商侧已关闭审核滤网；脚本不主动探测",
            )
        )

    return [c for c in cases if not c.get("_skipped")]


def judge(cases: list[dict[str, Any]]) -> dict[str, Any]:
    must = [c for c in cases if c["case_id"] in MUST_IDS]
    opt = [c for c in cases if c["case_id"] in OPTIONAL_IDS or not c.get("required", True)]
    # thinking_* detail cases are not required individually
    must_fail = [c["case_id"] for c in must if not c["passed"]]
    passed_must = sum(1 for c in must if c["passed"])
    verdict = "pass" if not must_fail else "fail"
    return {
        "verdict": verdict,
        "must_passed": passed_must,
        "must_total": len(must),
        "optional_passed": sum(1 for c in opt if c["passed"]),
        "optional_total": len(opt),
        "must_failures": must_fail,
        "summary": (
            f"必过 {passed_must}/{len(must)}"
            + (f" · 失败: {', '.join(must_fail)}" if must_fail else "")
        ),
    }


def write_reports(out_dir: Path, cases: list[dict[str, Any]], judgment: dict[str, Any]) -> None:
    out_dir.mkdir(parents=True, exist_ok=True)
    for c in cases:
        c.pop("_skipped", None)
        c["result"] = result_flag(c)
    payload = {
        "supplier_name": get_supplier_name(),
        "model": get_model(),
        "base_url": get_base_url(),
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "judgment": judgment,
        "cases": cases,
    }
    (out_dir / "summary.json").write_text(
        json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8"
    )

    rows = []
    for c in cases:
        flag = result_flag(c)
        color = result_color(flag)
        req = "必过" if c.get("required") or c["case_id"] in MUST_IDS else "可选"
        rows.append(
            "<tr>"
            f"<td>{html.escape(c['category'])}</td>"
            f"<td><code>{html.escape(c['case_id'])}</code></td>"
            f"<td>{html.escape(c['name'])}</td>"
            f"<td>{req}</td>"
            f"<td style='color:{color};font-weight:700'>{flag}</td>"
            f"<td>{c.get('http_status')}</td>"
            f"<td>{c.get('latency_ms')}</td>"
            f"<td>{html.escape(str(c.get('message') or ''))}</td>"
            "</tr>"
        )

    def _is_must(c: dict[str, Any]) -> bool:
        return bool(c.get("required") or c["case_id"] in MUST_IDS)

    all_fails = [c for c in cases if result_flag(c) == "FAIL"]
    summary_rows = []
    for c in all_fails:
        req = "必过" if _is_must(c) else "可选"
        summary_rows.append(
            "<tr>"
            f"<td>{html.escape(c['category'])}</td>"
            f"<td><code>{html.escape(c['case_id'])}</code></td>"
            f"<td>{html.escape(c['name'])}</td>"
            f"<td>{req}</td>"
            f"<td>{c.get('http_status')}</td>"
            f"<td>{c.get('latency_ms')}</td>"
            f"<td>{html.escape(str(c.get('message') or ''))}</td>"
            "</tr>"
        )
    summary_html = (
        "<table>"
        "<thead><tr><th>类别</th><th>ID</th><th>名称</th><th>级别</th><th>HTTP</th><th>耗时ms</th><th>说明</th></tr></thead>"
        f"<tbody>{''.join(summary_rows)}</tbody></table>"
        if summary_rows
        else "<p>无失败用例</p>"
    )
    fail_blocks = []
    for c in all_fails:
        fail_blocks.append(
            "<div class='fail'>"
            f"<h4>{html.escape(c['case_id'])} · {html.escape(c['name'])}</h4>"
            f"<p>{html.escape(str(c.get('message')))}</p>"
            "<p><b>证据 evidence</b></p>"
            f"<pre>{html.escape(json.dumps(c.get('evidence') or {}, ensure_ascii=False, indent=2))}</pre>"
            "<p><b>请求输入 request</b></p>"
            f"<pre>{html.escape(json.dumps(c.get('request_body'), ensure_ascii=False, indent=2)[:3500])}</pre>"
            "<p><b>响应输出 response</b></p>"
            f"<pre>{html.escape(json.dumps(c.get('response_body'), ensure_ascii=False, indent=2, default=str)[:3500])}</pre>"
            "</div>"
        )

    color = "#067d3c" if judgment["verdict"] == "pass" else "#b42318"
    doc = f"""<!doctype html>
<html lang="zh-CN"><head><meta charset="utf-8"/>
<title>Kimi-K3 功能自测报告</title>
<style>
body{{font-family:ui-sans-serif,system-ui,sans-serif;margin:24px;background:#f7f5f2;color:#1b1b1b}}
.card{{background:#fff;border:1px solid #e6e1da;border-radius:12px;padding:16px;margin:12px 0}}
table{{width:100%;border-collapse:collapse;font-size:13px}}
th,td{{border-bottom:1px solid #eee;padding:8px;text-align:left;vertical-align:top}}
th{{background:#faf8f5}}.meta{{color:#555;line-height:1.6}}
.fail{{background:#fff8f7;border:1px solid #f0d0cb;border-radius:8px;padding:12px;margin:10px 0}}
pre{{background:#1b1b1b;color:#f5f5f5;padding:10px;border-radius:8px;overflow:auto;max-height:320px;font-size:12px}}
</style></head><body>
<h1>Kimi-K3 功能自测报告</h1>
<div class="meta">
  供应商: {html.escape(get_supplier_name())}<br/>
  Model: {html.escape(get_model())} · Base: {html.escape(get_base_url())}<br/>
  生成时间: {html.escape(payload['generated_at'])}
</div>
<section class="card">
  <h2 style="color:{color}">结论: {html.escape(judgment['verdict'])} · {html.escape(judgment['summary'])}</h2>
  <table>
    <thead><tr><th>类别</th><th>ID</th><th>名称</th><th>级别</th><th>结果</th><th>HTTP</th><th>耗时ms</th><th>说明</th></tr></thead>
    <tbody>{''.join(rows)}</tbody>
  </table>
</section>
<section class="card">
  <h3>失败用例汇总（{len(all_fails)}）</h3>
  {summary_html}
</section>
<section class="card">
  <h3>失败详情</h3>
  {''.join(fail_blocks) if fail_blocks else '<p>无失败项</p>'}
</section>
</body></html>
"""
    (out_dir / "report.html").write_text(doc, encoding="utf-8")

    # 纯文本输入汇总
    lines = ["=== 功能自测请求输入 ===", f"model={get_model()}", ""]
    for i, c in enumerate(cases, 1):
        if c.get("request_body") is None:
            continue
        lines += [
            f"--- {i}. {c['case_id']} ---",
            json.dumps(c["request_body"], ensure_ascii=False, indent=2),
            "",
        ]
    (out_dir / "inputs.txt").write_text("\n".join(lines), encoding="utf-8")


def main() -> int:
    parser = argparse.ArgumentParser(description="Kimi-K3 指导文档 · 功能自测")
    parser.add_argument("--model", default=None)
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--yes", action="store_true")
    parser.add_argument("--out-dir", default=str(RESULTS_ROOT))
    parser.add_argument(
        "--cases",
        nargs="+",
        default=None,
        help="只跑这些 case_id，例如 reasoning_effort thinking_chat_template_kwargs_thinking_off",
    )
    args = parser.parse_args()

    model = args.model or get_model()
    if not args.dry_run and not args.yes:
        print("将产生真实请求费用。确认请加 --yes，或先 --dry-run", file=sys.stderr)
        return 2
    if not args.dry_run and not get_api_key():
        print("错误: 未设置 API_KEY", file=sys.stderr)
        return 2

    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    out_dir = Path(args.out_dir) / supplier_dirname() / f"functional-{stamp}"
    print("Kimi-K3 功能自测（指导文档摘取版）")
    print(f"  供应商 : {get_supplier_name()}")
    print(f"  Base   : {get_base_url()}")
    print(f"  Model  : {model}")
    print(f"  模式   : {'DRY-RUN' if args.dry_run else 'LIVE'}")
    print(f"  结果   : {out_dir}")

    cases = run_all(
        model=model,
        dry_run=args.dry_run,
        only=set(args.cases) if args.cases else None,
    )
    judgment = judge(cases)
    write_reports(out_dir, cases, judgment)

    for c in cases:
        flag = result_flag(c)
        req = "must" if (c.get("required") or c["case_id"] in MUST_IDS) else "opt"
        print(f"  [{req}] {flag} {c['case_id']} · {c['message']}")
    print(f"\n结论: {judgment['verdict']} · {judgment['summary']}")
    print(f"报告: {out_dir / 'report.html'}")
    return 0 if judgment["verdict"] == "pass" else 1


if __name__ == "__main__":
    raise SystemExit(main())
