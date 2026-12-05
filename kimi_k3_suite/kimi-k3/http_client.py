#!/usr/bin/env python3
"""指导文档自测脚本共用的 HTTP / 环境工具。

供 test_functional.py 等 guidance 脚本导入；实现复用 test_kimi_k3_models。
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

import test_kimi_k3_models as m

SAMPLE_IMAGE_URL = m.SAMPLE_IMAGE_URL
SAMPLE_VIDEO_URL = m.SAMPLE_VIDEO_URL
THINKING_MAX_TOKENS = m.THINKING_MAX_TOKENS
EFFORT_MAX_TOKENS = m.EFFORT_MAX_TOKENS

# 指导文档功能自测结果根目录：模型基准测试/results/kimi-k3-guidance/
RESULTS_ROOT = m.SCRIPTS_DIR / "results" / "kimi-k3-guidance"

get_base_url = m.get_base_url
get_api_key = m.get_api_key
get_supplier_name = m.get_supplier_name
supplier_dirname = m.supplier_dirname
chat_url = m.chat_url
post_chat = m.post_chat
post_chat_stream = m.post_chat_stream
extract_usage = m.extract_usage
score_reasoning_effort_level = m.score_reasoning_effort_level
reasoning_effort_low_high_differentiated = m.reasoning_effort_low_high_differentiated

assistant_message = m._assistant_message
content_text = m._content_text
has_tool_calls = m._has_tool_calls
parse_json_content = m._parse_json_content
reasoning_text = m._reasoning_text
redact = m._redact
tiny_mp4_b64 = m._tiny_mp4_b64
tiny_png_b64 = m._tiny_png_b64
tool_call_names = m._tool_call_names
weather_tools = m._weather_tools
is_auth_infra_error = m._is_auth_infra_error
is_transport_error = m._is_transport_error
is_unsupported_public_media_url = m._is_unsupported_public_media_url
judge_optional_public_media_url = m._judge_optional_public_media_url


def get_model() -> str:
    return (os.environ.get("MODEL") or m.DEFAULT_MODELS[0]).strip()


__all__ = [
    "SAMPLE_IMAGE_URL",
    "SAMPLE_VIDEO_URL",
    "THINKING_MAX_TOKENS",
    "EFFORT_MAX_TOKENS",
    "RESULTS_ROOT",
    "assistant_message",
    "chat_url",
    "content_text",
    "extract_usage",
    "score_reasoning_effort_level",
    "reasoning_effort_low_high_differentiated",
    "get_api_key",
    "get_base_url",
    "get_model",
    "get_supplier_name",
    "supplier_dirname",
    "has_tool_calls",
    "is_auth_infra_error",
    "is_transport_error",
    "is_unsupported_public_media_url",
    "judge_optional_public_media_url",
    "parse_json_content",
    "post_chat",
    "post_chat_stream",
    "reasoning_text",
    "redact",
    "tiny_mp4_b64",
    "tiny_png_b64",
    "tool_call_names",
    "weather_tools",
]
