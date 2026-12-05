#!/usr/bin/env python3
"""kimi-k3 · 模型接入功能检测（OpenAI Chat Completions API）。

口径：测 Chat Completions API。reasoning_effort 仅 low/high/max；
勿把其它产品线的档位别名（none/medium/xhigh 等）当作本 API 合法取值。

覆盖：连通性、协议完整性、多模态、工具调用、思考开关、结构化输出、
reasoning_effort、思考实际生效 + 采样参数约束、Prefix Cache 命中率；
输出 HTML/JSON/原始报文与输入摘要。
收尾日志按「功能」「思考生效 + 参数约束」「缓存命中率」分开；运行中逐条打印用例进度。

运行模式:
  --dry-run   不发真实 HTTP，用本地桩数据走完整流程（零费用，用于检查脚本/报告）
  --smoke     低成本冒烟：必过能力项 + 缩水缓存探针；会打真实 API（无需 --yes）
  --yes       确认产生费用；仅完整模式需要（非 dry-run 且非 smoke 时缺少则退出）
  完整模式    不加 --smoke：功能 + 思考/参数 + 完整缓存命中率（需 --yes，或改用 --dry-run）

用法:
  python3 test_kimi_k3_models.py --dry-run
  SUPPLIER_NAME='your-name' API_KEY='sk-XXXX' BASE_URL='https://your-gateway.example/v1' \\
    python3 test_kimi_k3_models.py --smoke
  SUPPLIER_NAME='your-name' API_KEY='sk-XXXX' BASE_URL='https://your-gateway.example/v1' \\
    python3 test_kimi_k3_models.py --yes
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import html
import json
import os
import random
import shlex
import sys
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import urlparse
from urllib.request import Request, urlopen

FAMILY_DIR = Path(__file__).resolve().parent
SCRIPTS_DIR = FAMILY_DIR.parent
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))
from common.latency_metrics import (  # noqa: E402
    fmt_ms,
    html_latency_section,
    sample_ttfb_ms,
    sample_ttft_ms,
    summarize_latency,
)
from common.report_footer import collect_run_id, html_report_footer, purpose_for  # noqa: E402
FIXTURES = SCRIPTS_DIR / "fixtures"
RESULTS_DIR = SCRIPTS_DIR / "results"

DEFAULT_BASE_URL = "https://your-gateway.example"
PROVIDER = "kimi"
PROTOCOL = "openai"
DEFAULT_MODELS = ["kimi-k3"]
DEFAULT_SUPPLIER_NAME = "unknown"

SUITE_FUNCTIONAL = "functional"
SUITE_THINKING_PARAM = "thinking_param"
SUITE_CACHE = "cache"
SUITE_LABELS = {
    SUITE_FUNCTIONAL: "功能",
    SUITE_THINKING_PARAM: "思考生效 + 参数约束",
    SUITE_CACHE: "缓存命中率",
}

THINK_PROMPT = "用两步说明 1+1 为什么等于 2。"
PARAM_PROMPT = "Reply with exactly: ok"
# 思考探针需要足够输出预算：过小会导致 finish_reason=length，
# 思考被截断或挤进 content，误判为「未返回思考内容」。
# 与 reasoning_effort 探针对齐，默认 2048。
THINKING_MAX_TOKENS = 2048
EFFORT_MAX_TOKENS = 2048
FIXED_SAMPLING = {
    "temperature": 1.0,
    "top_p": 0.95,
    "n": 1,
    "presence_penalty": 0,
    "frequency_penalty": 0,
}

# 公网样例媒体（需上游可拉取）
SAMPLE_IMAGE_URL = (
    "https://interactive-examples.mdn.mozilla.net/media/cc0-images/"
    "grapefruit-slice-332-332.jpg"
)
SAMPLE_VIDEO_URL = (
    "https://interactive-examples.mdn.mozilla.net/media/cc0-videos/flower.mp4"
)

# 权重合计 100；GATE 失败则 verdict=fail
CHECK_WEIGHTS = {
    "http_ok": 4,
    "ping_ok": 4,
    "model_match": 2,
    "usage_present": 4,
    "stream_integrity": 10,
    "usage_stream": 8,
    "image_base64": 10,
    "video_base64": 10,
    "tool_choice": 12,
    "structured_output": 10,
    "reasoning_effort": 10,
    "thinking_switch": 8,
    "cache_hit": 8,
}
assert sum(CHECK_WEIGHTS.values()) == 100

GATE_CHECKS = frozenset(
    {
        "ping_ok",
        "http_ok",
        "stream_integrity",
        "usage_stream",
        "image_base64",
        "video_base64",
        "tool_choice",
        "structured_output",
        "reasoning_effort",
        "thinking_switch",
        "cache_hit",
    }
)

_REQUEST_DUMP_SEQ = 0
_DEV_PREVIEW_STR_MAX = 240
WAIVED_CASE_IDS = frozenset({"optional.tool_choice_function"})
# 功能汇总行：子项失败时错误汇总只展示叶子用例，不重复列出门禁/汇总行
ROLLUP_CASE_IDS = frozenset(
    {
        "must.tool_choice",
        "must.thinking_switch",
        "must.structured_output",
    }
)


def _cap_result_flag(c: dict[str, Any]) -> str:
    if c.get("passed"):
        return "PASS"
    if c.get("case_id") in WAIVED_CASE_IDS:
        return "SKIP"
    return "FAIL"


def get_base_url() -> str:
    return os.environ.get("BASE_URL", DEFAULT_BASE_URL).rstrip("/")


def get_api_key() -> str:
    return (os.environ.get("API_KEY") or "").strip()


def get_supplier_name() -> str:
    return os.environ.get("SUPPLIER_NAME", DEFAULT_SUPPLIER_NAME)


def apply_runtime_env(
    *,
    api_key: str | None = None,
    base_url: str | None = None,
    supplier_name: str | None = None,
) -> None:
    """命令行参数写入环境（优先于未设置的环境变量）。"""
    if api_key:
        os.environ["API_KEY"] = api_key.strip()
    if base_url:
        os.environ["BASE_URL"] = base_url.strip().rstrip("/")
    if supplier_name:
        os.environ["SUPPLIER_NAME"] = supplier_name.strip()


def supplier_dirname() -> str:
    """文件系统安全的目录名（写入结果目录用）。"""
    name = (get_supplier_name() or DEFAULT_SUPPLIER_NAME).strip() or DEFAULT_SUPPLIER_NAME
    for ch in ("/", "\\", ":", ".."):
        name = name.replace(ch, "_")
    return name


def chat_url() -> str:
    base = get_base_url().rstrip("/")
    if base.endswith("/chat/completions"):
        return base
    if base.endswith("/v1"):
        return f"{base}/chat/completions"
    return f"{base}/v1/chat/completions"


def _redact_secret(value: str) -> str:
    if not value:
        return ""
    if len(value) <= 12:
        return "***"
    return value[:6] + "…" + value[-4:]


def _redact(value: Any) -> Any:
    if isinstance(value, dict):
        out = {}
        for k, v in value.items():
            if str(k).lower() in {"authorization", "api_key", "x-api-key"}:
                out[k] = "***"
            else:
                out[k] = _redact(v)
        return out
    if isinstance(value, list):
        return [_redact(v) for v in value]
    if isinstance(value, str) and len(value) > 400:
        return f"{value[:120]}…<{len(value)} chars>"
    return value


def _preview_json(value: Any, max_str: int = _DEV_PREVIEW_STR_MAX) -> Any:
    if isinstance(value, str):
        if len(value) <= max_str:
            return value
        return f"{value[:max_str]}…<{len(value)} chars total>"
    if isinstance(value, list):
        return [_preview_json(v, max_str) for v in value]
    if isinstance(value, dict):
        return {k: _preview_json(v, max_str) for k, v in value.items()}
    return value


def format_curl(
    url: str,
    headers: dict[str, str],
    *,
    body_inline: str | None = None,
    body_file: str | None = None,
) -> str:
    lines = [f"curl -sS -X POST {shlex.quote(url)}"]
    for k, v in headers.items():
        lines.append(f"  -H {shlex.quote(f'{k}: {v}')}")
    if body_file:
        lines.append(f"  -d @{shlex.quote(body_file)}")
    elif body_inline is not None:
        lines.append(f"  -d {shlex.quote(body_inline)}")
    return " \\\n".join(lines)


def _log_case_start(case_id: str, name: str = "") -> None:
    extra = f" · {name}" if name else ""
    print(f"    → 开始 {case_id}{extra}", flush=True)


def _log_request_start(label: str) -> None:
    print(f"       · 请求 {label} ...", flush=True)


def _log_request_done(sample: dict[str, Any] | None, label: str = "") -> None:
    s = sample or {}
    ok = "OK" if s.get("ok") else "ERR"
    ms = s.get("elapsed_ms")
    ms_s = f"{ms:.0f}ms" if isinstance(ms, (int, float)) else "—"
    tail = f" · {label}" if label else ""
    err = s.get("error")
    err_s = f" · {err}" if err and not s.get("ok") else ""
    print(f"       · 响应 {ok} HTTP {s.get('status')} · {ms_s}{tail}{err_s}", flush=True)


def _log_case_done(
    *,
    case_id: str,
    passed: bool,
    message: str,
    sample: dict[str, Any] | None = None,
    severity: str = "",
) -> None:
    flag = "PASS" if passed else "FAIL"
    sev = f"[{severity}] " if severity else ""
    http = ""
    if sample is not None:
        http = f" · HTTP {sample.get('status')}"
    print(f"    ← {sev}{flag} {case_id}{http} · {message}", flush=True)


def print_outgoing_request(
    url: str,
    headers: dict[str, str],
    body: dict[str, Any],
    *,
    raw: bytes,
    dump_dir: Path | None = None,
    label: str = "",
) -> None:
    global _REQUEST_DUMP_SEQ
    _REQUEST_DUMP_SEQ += 1
    parsed = urlparse(url)
    wire_text = raw.decode("utf-8")
    title = f"DEV REQUEST #{_REQUEST_DUMP_SEQ}"
    if label:
        title += f" · {label}"

    print(f"\n========== {title} ==========", flush=True)
    print("--- HTTP (key 脱敏) ---", flush=True)
    print(f"POST {parsed.path or '/'} HTTP/1.1", flush=True)
    print(f"Host: {parsed.netloc}", flush=True)
    for k, v in headers.items():
        if k.lower() == "authorization" and v.lower().startswith("bearer "):
            print(f"{k}: Bearer {_redact_secret(v[7:])}", flush=True)
        else:
            print(f"{k}: {v}", flush=True)
    print(f"Content-Length: {len(raw)}", flush=True)
    print(flush=True)
    print("--- Body preview (长字段已截断) ---", flush=True)
    print(json.dumps(_preview_json(body), ensure_ascii=False, indent=2), flush=True)

    if dump_dir is not None:
        dump_dir.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
        stem = dump_dir / f"dev-req-{stamp}-{_REQUEST_DUMP_SEQ:02d}"
        body_path = Path(f"{stem}.json")
        curl_path = Path(f"{stem}.curl.sh")
        body_path.write_bytes(raw)
        if len(raw) > 2000:
            curl_cmd = format_curl(url, headers, body_file=str(body_path.resolve()))
        else:
            curl_cmd = format_curl(url, headers, body_inline=wire_text)
        curl_path.write_text(
            "#!/usr/bin/env bash\nset -euo pipefail\n" + curl_cmd + "\n",
            encoding="utf-8",
        )
        try:
            curl_path.chmod(0o755)
        except OSError:
            pass
        print("--- Saved ---", flush=True)
        print(f"body: {body_path}", flush=True)
        print(f"curl: {curl_path}", flush=True)
    else:
        curl_cmd = format_curl(url, headers, body_inline=wire_text)

    print("--- CURL ---", flush=True)
    print(curl_cmd, flush=True)
    print("=" * 48 + "\n", flush=True)


def post_chat(
    body: dict[str, Any],
    *,
    timeout: float = 180.0,
    print_request: bool = False,
    request_dump_dir: Path | None = None,
    request_label: str = "",
) -> dict[str, Any]:
    url = chat_url()
    api_key = get_api_key()
    raw = json.dumps(body, ensure_ascii=False).encode("utf-8")
    headers = {
        "Content-Type": "application/json",
        "Authorization": f"Bearer {api_key}",
    }
    if print_request:
        print_outgoing_request(
            url,
            headers,
            body,
            raw=raw,
            dump_dir=request_dump_dir,
            label=request_label,
        )

    req = Request(url, data=raw, headers=headers, method="POST")
    t0 = time.perf_counter()
    try:
        with urlopen(req, timeout=timeout) as resp:
            status = resp.status
            resp_headers = {k.lower(): v for k, v in resp.headers.items()}
            resp_body = resp.read().decode("utf-8", errors="replace")
    except HTTPError as e:
        status = e.code
        resp_headers = {k.lower(): v for k, v in (e.headers.items() if e.headers else [])}
        try:
            resp_body = e.read().decode("utf-8", errors="replace")
        except Exception:  # noqa: BLE001
            resp_body = ""
    except (URLError, TimeoutError, OSError) as e:
        return {
            "ok": False,
            "status": None,
            "elapsed_ms": int((time.perf_counter() - t0) * 1000),
            "error": f"{type(e).__name__}: {e}",
            "request": {"url": url, "body": body},
            "response": None,
        }

    elapsed_ms = int((time.perf_counter() - t0) * 1000)
    try:
        parsed = json.loads(resp_body) if resp_body else None
    except json.JSONDecodeError:
        parsed = {"_raw": resp_body}

    err = None
    if not (200 <= status < 300):
        snippet = ""
        if isinstance(parsed, dict):
            snippet = str(parsed.get("error") or parsed.get("message") or "")[:200]
        elif resp_body:
            snippet = resp_body[:200]
        err = f"HTTP {status}" + (f" · {snippet}" if snippet else "")

    if print_request:
        print("---------- RESPONSE ----------", flush=True)
        print(f"Status: {status} | {elapsed_ms} ms", flush=True)
        if err:
            print(f"Error: {err}", flush=True)
        if isinstance(parsed, dict) and 200 <= status < 300:
            usage = parsed.get("usage") or {}
            print(
                f"model={parsed.get('model')} usage={json.dumps(usage, ensure_ascii=False)}",
                flush=True,
            )
        print("------------------------------\n", flush=True)

    return {
        "ok": 200 <= status < 300,
        "status": status,
        "elapsed_ms": elapsed_ms,
        "error": err,
        "request": {"url": url, "body": body},
        "response": {"headers": resp_headers, "body": parsed, "raw": resp_body},
    }


def post_chat_stream(
    body: dict[str, Any],
    *,
    timeout: float = 180.0,
    print_request: bool = False,
    request_dump_dir: Path | None = None,
    request_label: str = "",
) -> dict[str, Any]:
    """流式 Chat Completions：统计 SSE 分片、[DONE]、末包 usage。"""
    url = chat_url()
    api_key = get_api_key()
    payload = dict(body)
    payload["stream"] = True
    if "stream_options" not in payload:
        payload["stream_options"] = {"include_usage": True}
    raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    headers = {
        "Content-Type": "application/json",
        "Authorization": f"Bearer {api_key}",
        "Accept": "text/event-stream",
    }
    if print_request:
        print_outgoing_request(
            url,
            headers,
            payload,
            raw=raw,
            dump_dir=request_dump_dir,
            label=request_label,
        )

    req = Request(url, data=raw, headers=headers, method="POST")
    t0 = time.perf_counter()
    chunks: list[dict[str, Any]] = []
    saw_done = False
    usage: dict[str, Any] | None = None
    text_parts: list[str] = []
    status: int | None = None
    resp_headers: dict[str, str] = {}
    raw_preview: list[str] = []
    ttft_ms: float | None = None
    ttfb_ms: float | None = None

    try:
        with urlopen(req, timeout=timeout) as resp:
            status = resp.status
            ttfb_ms = round((time.perf_counter() - t0) * 1000, 1)
            resp_headers = {k.lower(): v for k, v in resp.headers.items()}
            while True:
                line = resp.readline()
                if not line:
                    break
                line_s = line.decode("utf-8", errors="replace").rstrip("\r\n")
                if len(raw_preview) < 40:
                    raw_preview.append(line_s)
                if not line_s or not line_s.startswith("data:"):
                    continue
                data_s = line_s[5:].strip()
                if data_s == "[DONE]":
                    saw_done = True
                    break
                try:
                    obj = json.loads(data_s)
                except json.JSONDecodeError:
                    continue
                if not isinstance(obj, dict):
                    continue
                chunks.append(obj)
                if obj.get("usage"):
                    usage = obj.get("usage") if isinstance(obj.get("usage"), dict) else usage
                choices = obj.get("choices") or []
                if choices:
                    delta = choices[0].get("delta") or {}
                    piece = delta.get("content") or delta.get("reasoning_content") or ""
                    if piece:
                        text_parts.append(str(piece))
                        if ttft_ms is None:
                            ttft_ms = round((time.perf_counter() - t0) * 1000, 1)
    except HTTPError as e:
        status = e.code
        try:
            err_body = e.read().decode("utf-8", errors="replace")[:400]
        except Exception:  # noqa: BLE001
            err_body = ""
        return {
            "ok": False,
            "status": status,
            "elapsed_ms": int((time.perf_counter() - t0) * 1000),
            "error": f"HTTP {status}" + (f" · {err_body}" if err_body else ""),
            "request": {"url": url, "body": payload},
            "response": {
                "headers": {},
                "body": {
                    "stream": True,
                    "chunk_count": 0,
                    "saw_done": False,
                    "usage": None,
                    "content": "",
                },
                "raw": "\n".join(raw_preview),
            },
            "stream_meta": {"chunk_count": 0, "saw_done": False},
        }
    except (URLError, TimeoutError, OSError) as e:
        return {
            "ok": False,
            "status": None,
            "elapsed_ms": int((time.perf_counter() - t0) * 1000),
            "error": f"{type(e).__name__}: {e}",
            "request": {"url": url, "body": payload},
            "response": None,
            "stream_meta": {"chunk_count": 0, "saw_done": False},
        }

    elapsed_ms = int((time.perf_counter() - t0) * 1000)
    chunk_count = len(chunks)
    ok = bool(status and 200 <= status < 300 and chunk_count >= 2 and saw_done)
    err = None
    if not (status and 200 <= status < 300):
        err = f"HTTP {status}"
    elif chunk_count < 2:
        err = f"SSE 分片不足: {chunk_count}（需 ≥2）"
    elif not saw_done:
        err = "未收到 [DONE]，疑似中途断流"

    body_out = {
        "stream": True,
        "object": "chat.completion.chunk",
        "chunk_count": chunk_count,
        "saw_done": saw_done,
        "usage": usage,
        "content": "".join(text_parts),
        "model": (chunks[0].get("model") if chunks else None),
        "choices": [{"message": {"role": "assistant", "content": "".join(text_parts)}}],
    }
    return {
        "ok": ok,
        "status": status,
        "elapsed_ms": elapsed_ms,
        "ttft_ms": ttft_ms,
        "ttfb_ms": ttfb_ms,
        "error": err,
        "request": {"url": url, "body": payload},
        "response": {"headers": resp_headers, "body": body_out, "raw": "\n".join(raw_preview)},
        "stream_meta": {
            "chunk_count": chunk_count,
            "saw_done": saw_done,
            "ttft_ms": ttft_ms,
            "ttfb_ms": ttfb_ms,
        },
    }


def _assistant_message(sample: dict[str, Any] | None) -> dict[str, Any]:
    body = ((sample or {}).get("response") or {}).get("body")
    if not isinstance(body, dict):
        return {}
    choices = body.get("choices") or []
    if not choices:
        return {}
    msg = choices[0].get("message") or choices[0].get("delta") or {}
    return msg if isinstance(msg, dict) else {}


def _has_tool_calls(sample: dict[str, Any] | None) -> bool:
    msg = _assistant_message(sample)
    return bool(msg.get("tool_calls"))


def _tool_call_names(sample: dict[str, Any] | None) -> list[str]:
    names: list[str] = []
    for tc in (_assistant_message(sample).get("tool_calls") or []):
        if not isinstance(tc, dict):
            continue
        fn = tc.get("function") or {}
        name = fn.get("name") if isinstance(fn, dict) else None
        if isinstance(name, str) and name:
            names.append(name)
    return names


def _reasoning_text(sample: dict[str, Any] | None) -> str:
    msg = _assistant_message(sample)
    for key in ("reasoning_content", "reasoning", "thinking"):
        val = msg.get(key)
        if isinstance(val, str) and val.strip():
            return val
    return ""


def _content_text(sample: dict[str, Any] | None) -> str:
    msg = _assistant_message(sample)
    content = msg.get("content")
    if isinstance(content, str):
        return content
    body = ((sample or {}).get("response") or {}).get("body")
    if isinstance(body, dict) and isinstance(body.get("content"), str):
        return body["content"]
    return ""


def _parse_json_content(text: str) -> Any | None:
    text = (text or "").strip()
    if not text:
        return None
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        # 容忍 markdown 代码围栏
        if "```" in text:
            inner = text.split("```", 2)
            if len(inner) >= 2:
                chunk = inner[1]
                if chunk.startswith("json"):
                    chunk = chunk[4:]
                try:
                    return json.loads(chunk.strip())
                except json.JSONDecodeError:
                    return None
        return None


def _weather_tools() -> list[dict[str, Any]]:
    return [
        {
            "type": "function",
            "function": {
                "name": "get_weather",
                "description": "查询城市天气",
                "parameters": {
                    "type": "object",
                    "properties": {"city": {"type": "string"}},
                    "required": ["city"],
                },
            },
        },
        {
            "type": "function",
            "function": {
                "name": "get_time",
                "description": "查询城市时间",
                "parameters": {
                    "type": "object",
                    "properties": {"city": {"type": "string"}},
                    "required": ["city"],
                },
            },
        },
    ]


def _as_int(value: Any) -> int | None:
    if value is None:
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def extract_usage(resp_body: dict[str, Any] | None) -> dict[str, Any]:
    if not isinstance(resp_body, dict):
        return {}
    usage = resp_body.get("usage") or {}
    if not isinstance(usage, dict):
        usage = {}
    details = usage.get("prompt_tokens_details") or usage.get("input_tokens_details") or {}
    if not isinstance(details, dict):
        details = {}
    cached = (
        _as_int(usage.get("cached_tokens"))
        or _as_int(usage.get("cache_read_input_tokens"))
        or _as_int(usage.get("prompt_cache_hit_tokens"))
        or _as_int(details.get("cached_tokens"))
        or _as_int(details.get("cache_read_tokens"))
        or 0
    )
    prompt = _as_int(usage.get("prompt_tokens") or usage.get("input_tokens")) or 0
    completion = _as_int(usage.get("completion_tokens") or usage.get("output_tokens")) or 0
    reasoning = extract_reasoning_tokens(usage)
    return {
        "prompt_tokens": prompt,
        "completion_tokens": completion,
        "cached_tokens": cached,
        "reasoning_tokens": reasoning,
        "raw": usage,
        "model": resp_body.get("model"),
    }


def extract_reasoning_tokens(usage: dict[str, Any] | None) -> int | None:
    if not usage:
        return None
    direct = _as_int(usage.get("reasoning_tokens"))
    if direct is not None:
        return direct
    for key in ("completion_tokens_details", "output_tokens_details", "prompt_tokens_details"):
        details = usage.get(key)
        if isinstance(details, dict):
            val = _as_int(details.get("reasoning_tokens"))
            if val is not None:
                return val
    return None


def score_reasoning_effort_level(sample: dict[str, Any] | None) -> dict[str, Any]:
    """K3 reasoning_effort 单档判定。

    官方（platform.kimi.ai/docs/guide/use-thinking-models）：K3 始终思考，
    响应以 message.reasoning_content 为准；usage.reasoning_tokens 可选。
    指导 2.8 要求回传各档思考量并至少 low/high 可区分——有 tokens 用 tokens，
    否则用 reasoning_content 长度。
    """
    usage = extract_usage(((sample or {}).get("response") or {}).get("body"))
    rtok = usage.get("reasoning_tokens")
    rtext = _reasoning_text(sample)
    rchars = len(rtext.strip()) if rtext else 0
    http_ok = bool((sample or {}).get("ok"))
    thinking = rchars > 0 or (isinstance(rtok, int) and rtok > 0)
    return {
        "http_status": (sample or {}).get("status"),
        "reasoning_tokens": rtok,
        "reasoning_chars": rchars,
        "has_reasoning_content": rchars > 0,
        "passed": http_ok and thinking,
        "error": (sample or {}).get("error"),
    }


def reasoning_effort_low_high_differentiated(
    low_row: dict[str, Any], high_row: dict[str, Any]
) -> bool:
    lt, ht = low_row.get("reasoning_tokens"), high_row.get("reasoning_tokens")
    if isinstance(lt, int) and isinstance(ht, int):
        return int(lt) != int(ht)
    return int(low_row.get("reasoning_chars") or 0) != int(
        high_row.get("reasoning_chars") or 0
    )


def _load_b64(path: Path) -> str:
    return base64.b64encode(path.read_bytes()).decode("ascii")


def _tiny_png_b64() -> str:
    path = FIXTURES / "tiny.png"
    if path.exists():
        return _load_b64(path)
    return (
        "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg=="
    )


def _tiny_mp4_b64() -> str:
    path = FIXTURES / "tiny.mp4"
    if not path.exists():
        raise FileNotFoundError(
            f"缺少视频夹具 {path}。请先: ffmpeg -y -f lavfi -i color=c=blue:s=64x64:d=0.2 "
            f"-c:v libx264 -pix_fmt yuv420p -t 0.2 {path}"
        )
    return _load_b64(path)


def _dry_sample(model: str, body: dict[str, Any], *, cached: int = 0, reasoning: int | None = 32) -> dict[str, Any]:
    return {
        "ok": True,
        "status": 0,
        "elapsed_ms": 40,
        "ttfb_ms": 12.0,
        "error": None,
        "request": {"url": chat_url(), "body": body},
        "response": {
            "headers": {},
            "body": {
                "model": model,
                "choices": [
                    {
                        "finish_reason": "stop",
                        "message": {"role": "assistant", "content": "ok"},
                    }
                ],
                "usage": {
                    "prompt_tokens": 7000 if cached else 120,
                    "completion_tokens": 8,
                    "cached_tokens": cached,
                    "reasoning_tokens": reasoning,
                    "completion_tokens_details": {"reasoning_tokens": reasoning},
                },
            },
            "raw": "",
        },
    }


# ---------------------------------------------------------------------------
# Capability cases
# ---------------------------------------------------------------------------


def run_capability_cases(
    model: str,
    *,
    dry_run: bool,
    smoke: bool,
    print_request: bool,
    dump_dir: Path | None,
) -> list[dict[str, Any]]:
    """功能能力用例。"""
    cases: list[dict[str, Any]] = []

    def call(body: dict[str, Any], label: str, timeout: float = 180.0) -> dict[str, Any]:
        _log_request_start(label)
        if dry_run:
            sample = _dry_sample(model, body)
            # 结构化 / 工具场景给更贴合的 dry 响应
            if body.get("tools") and body.get("tool_choice") not in (None, "none", "auto"):
                tc = body.get("tool_choice")
                force = tc == "required" or (
                    isinstance(tc, dict)
                    and (
                        tc.get("type") in {"function", "allowed_tools"}
                        or tc.get("function")
                    )
                )
                if force:
                    sample["response"]["body"]["choices"][0]["message"] = {
                        "role": "assistant",
                        "content": "",
                        "tool_calls": [
                            {
                                "id": "call_dry",
                                "type": "function",
                                "function": {
                                    "name": "get_weather",
                                    "arguments": '{"city":"杭州"}',
                                },
                            }
                        ],
                    }
            if body.get("response_format"):
                sample["response"]["body"]["choices"][0]["message"]["content"] = (
                    '{"city":"Hangzhou","temp":26}'
                )
            if body.get("enable_thinking") is True or (
                isinstance(body.get("thinking"), dict)
                and body["thinking"].get("type") == "enabled"
            ) or (
                isinstance(body.get("chat_template_kwargs"), dict)
                and (
                    body["chat_template_kwargs"].get("enable_thinking") is True
                    or body["chat_template_kwargs"].get("thinking") is True
                )
            ):
                sample["response"]["body"]["choices"][0]["message"]["reasoning_content"] = (
                    "dry-run thinking"
                )
            _log_request_done(sample, label)
            return sample
        sample = post_chat(
            body,
            timeout=timeout,
            print_request=print_request,
            request_dump_dir=dump_dir,
            request_label=label,
        )
        _log_request_done(sample, label)
        return sample

    def call_stream(body: dict[str, Any], label: str, timeout: float = 180.0) -> dict[str, Any]:
        _log_request_start(label)
        if dry_run:
            payload = dict(body)
            payload["stream"] = True
            payload.setdefault("stream_options", {"include_usage": True})
            sample = {
                "ok": True,
                "status": 0,
                "elapsed_ms": 40,
                "ttft_ms": 18.0,
                "ttfb_ms": 12.0,
                "error": None,
                "request": {"url": chat_url(), "body": payload},
                "response": {
                    "headers": {},
                    "body": {
                        "stream": True,
                        "chunk_count": 3,
                        "saw_done": True,
                        "usage": {
                            "prompt_tokens": 12,
                            "completion_tokens": 8,
                            "total_tokens": 20,
                        },
                        "content": "春天来了。",
                        "model": model,
                        "choices": [
                            {"message": {"role": "assistant", "content": "春天来了。"}}
                        ],
                    },
                    "raw": "data: {}\n\ndata: [DONE]\n",
                },
                "stream_meta": {
                    "chunk_count": 3,
                    "saw_done": True,
                    "ttft_ms": 18.0,
                    "ttfb_ms": 12.0,
                },
            }
            _log_request_done(sample, label)
            return sample
        sample = post_chat_stream(
            body,
            timeout=timeout,
            print_request=print_request,
            request_dump_dir=dump_dir,
            request_label=label,
        )
        _log_request_done(sample, label)
        return sample

    def add_case(
        *,
        case_id: str,
        name: str,
        severity: str,
        passed: bool,
        sample: dict[str, Any] | None,
        message: str,
        checklist_item: str,
        check_id: str | None = None,
        evidence: dict[str, Any] | None = None,
        inputs: list[dict[str, Any]] | None = None,
        suite: str = SUITE_FUNCTIONAL,
    ) -> None:
        cases.append(
            {
                "case_id": case_id,
                "check_id": check_id,
                "name": name,
                "severity": severity,
                "passed": passed,
                "sample": sample,
                "message": message,
                "evidence": evidence or {},
                "checklist_item": checklist_item,
                "inputs": inputs or [],
                "suite": suite,
            }
        )
        _log_case_done(
            case_id=case_id,
            passed=passed,
            message=message,
            sample=sample,
            severity=severity,
        )

    print(f"    ---- {SUITE_LABELS[SUITE_FUNCTIONAL]} ----", flush=True)

    # ---------- 2.2 协议完整性 ----------
    _log_case_start("must.stream_integrity", "协议 · Stream 完整性")
    body_stream = {
        "model": model,
        "max_tokens": 64,
        "messages": [{"role": "user", "content": "请用中文写一句关于春天的话。"}],
    }
    sample_stream = call_stream(body_stream, "capability · stream_integrity")
    meta = sample_stream.get("stream_meta") or {}
    add_case(
        case_id="must.stream_integrity",
        check_id="stream_integrity",
        name="协议 · Stream 完整性",
        severity="must",
        passed=bool(sample_stream.get("ok")),
        sample=sample_stream,
        message=(
            f"SSE chunks={meta.get('chunk_count')} done={meta.get('saw_done')}"
            if sample_stream.get("ok")
            else f"失败: {sample_stream.get('error')}"
        ),
        checklist_item="Stream 完整性（≥2 分片 + [DONE]）",
        evidence={"chunk_count": meta.get("chunk_count"), "saw_done": meta.get("saw_done")},
        inputs=[{"label": "stream", "body": {**body_stream, "stream": True}}],
    )

    body_usage_ns = {
        "model": model,
        "max_tokens": 32,
        "stream": False,
        "messages": [{"role": "user", "content": "只回复：ok"}],
    }
    sample_usage_ns = call(body_usage_ns, "capability · usage_non_stream")
    usage_ns = extract_usage(((sample_usage_ns.get("response") or {}).get("body")))
    usage_ns_ok = bool(sample_usage_ns.get("ok")) and all(
        usage_ns.get(k) is not None and int(usage_ns.get(k) or 0) >= 0
        for k in ("prompt_tokens", "completion_tokens")
    ) and (
        ((sample_usage_ns.get("response") or {}).get("body") or {}).get("usage")
        if isinstance((sample_usage_ns.get("response") or {}).get("body"), dict)
        else None
    ) is not None
    # total_tokens 可选但尽量检查
    raw_u = usage_ns.get("raw") or {}
    has_total = raw_u.get("total_tokens") is not None or (
        int(usage_ns.get("prompt_tokens") or 0) + int(usage_ns.get("completion_tokens") or 0) > 0
    )
    usage_ns_ok = usage_ns_ok and has_total
    add_case(
        case_id="must.usage_non_stream",
        check_id=None,  # 计入 usage_present / 报告明细
        name="协议 · Usage 非流式",
        severity="must",
        passed=usage_ns_ok,
        sample=sample_usage_ns,
        message=(
            f"usage prompt/completion={usage_ns.get('prompt_tokens')}/{usage_ns.get('completion_tokens')}"
            if usage_ns_ok
            else f"缺少 usage 字段: {sample_usage_ns.get('error') or usage_ns}"
        ),
        checklist_item="Usage 字段 · 非流式",
        evidence={"usage": usage_ns.get("raw") or usage_ns},
        inputs=[{"label": "non_stream", "body": body_usage_ns}],
    )

    body_usage_s = {
        "model": model,
        "max_tokens": 32,
        "messages": [{"role": "user", "content": "只回复：ok"}],
        "stream_options": {"include_usage": True},
    }
    sample_usage_s = call_stream(body_usage_s, "capability · usage_stream")
    usage_s_body = ((sample_usage_s.get("response") or {}).get("body")) or {}
    usage_s = extract_usage(usage_s_body if isinstance(usage_s_body, dict) else None)
    # stream body 把 usage 放顶层
    if not usage_s.get("prompt_tokens") and isinstance(usage_s_body, dict):
        usage_s = extract_usage({"usage": usage_s_body.get("usage"), "model": usage_s_body.get("model")})
    usage_s_ok = bool(sample_usage_s.get("ok")) and bool(
        usage_s.get("prompt_tokens") or usage_s.get("completion_tokens") or usage_s_body.get("usage")
    )
    add_case(
        case_id="must.usage_stream",
        check_id="usage_stream",
        name="协议 · Usage 流式",
        severity="must",
        passed=usage_s_ok,
        sample=sample_usage_s,
        message=(
            "流式末包含 usage"
            if usage_s_ok
            else f"流式缺少 usage: {sample_usage_s.get('error')}"
        ),
        checklist_item="Usage 字段 · 流式（include_usage）",
        evidence={"usage": usage_s_body.get("usage") if isinstance(usage_s_body, dict) else None},
        inputs=[{"label": "stream+include_usage", "body": {**body_usage_s, "stream": True}}],
    )

    # ---------- 2.3 多模态：Image_base64 / Video_base64 必过 ----------
    png = "DRYRUN" if dry_run else _tiny_png_b64()
    body_img_b64 = {
        "model": model,
        "max_tokens": 64,
        "stream": False,
        "messages": [
            {
                "role": "user",
                "content": [
                    {
                        "type": "image_url",
                        "image_url": {"url": f"data:image/png;base64,{png}"},
                    },
                    {"type": "text", "text": "这张图是什么颜色？一句话回答。"},
                ],
            }
        ],
    }
    sample_img = call(body_img_b64, "capability · image_base64", timeout=300)
    add_case(
        case_id="must.image_base64",
        check_id="image_base64",
        name="多模态图像 · Image_base64",
        severity="must",
        passed=bool(sample_img.get("ok")),
        sample=sample_img,
        message="Image_base64 可用" if sample_img.get("ok") else f"不可用: {sample_img.get('error')}",
        checklist_item="Image_base64",
        inputs=[{"label": "image_base64", "body": body_img_b64}],
    )

    b64 = "DRYRUN" if dry_run else _tiny_mp4_b64()
    body_v = {
        "model": model,
        "max_tokens": 128,
        "stream": False,
        "messages": [
            {
                "role": "user",
                "content": [
                    {
                        "type": "video_url",
                        "video_url": {"url": f"data:video/mp4;base64,{b64}"},
                    },
                    {"type": "text", "text": "用一句话描述视频画面。"},
                ],
            }
        ],
    }
    sample_v = call(body_v, "capability · video_base64", timeout=300)
    passed_v = bool(sample_v.get("ok"))
    evidence_v: dict[str, Any] = {"mode": "video_url+data_uri"}
    inputs_v: list[dict[str, Any]] = [{"label": "video_url+data_uri", "body": body_v}]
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
        sample_named = call(body_named, "capability · video_base64(type)", timeout=300)
        inputs_v.append({"label": "type=video_base64 (fallback)", "body": body_named})
        evidence_v["fallback"] = {
            "status": sample_named.get("status"),
            "error": sample_named.get("error"),
        }
        if sample_named.get("ok"):
            passed_v = True
            sample_v = sample_named
            evidence_v["mode"] = "type=video_base64"
    add_case(
        case_id="must.video_base64",
        check_id="video_base64",
        name="多模态视频 · Video_base64",
        severity="must",
        passed=passed_v,
        sample=sample_v,
        message="Video_base64 可用" if passed_v else f"不可用: {sample_v.get('error')}",
        checklist_item="Video_base64",
        evidence=evidence_v,
        inputs=inputs_v,
    )

    # ---------- 2.4 工具调用 + tool_choice（Auto/Required/Function/Allowed_tools/None/Default） ----------
    tools = _weather_tools()
    weather_q = "北京今天天气怎么样？请按需使用工具。"
    tool_branch_results: dict[str, Any] = {}
    _TOOL_CHOICE_OMIT = object()

    # Tool Call 能力（不强制 choice）
    body_tool_cap = {
        "model": model,
        "max_tokens": 256,
        "stream": False,
        "messages": [{"role": "user", "content": weather_q}],
        "tools": tools,
    }
    sample_tool_cap = call(body_tool_cap, "capability · tool_call")
    add_case(
        case_id="must.tool_call",
        check_id=None,
        name="工具调用 · Tool Call 能力",
        severity="must",
        passed=bool(sample_tool_cap.get("ok")),
        sample=sample_tool_cap,
        message=(
            "tools 可用"
            if sample_tool_cap.get("ok")
            else f"失败: {sample_tool_cap.get('error')}"
        ),
        checklist_item="Tool Call 能力",
        evidence={"has_tool_calls": _has_tool_calls(sample_tool_cap)},
        inputs=[{"label": "tools", "body": body_tool_cap}],
    )

    def run_tool_choice(
        label: str,
        tool_choice: Any,
        *,
        expect_calls: bool | None,
        sample: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        body = {
            "model": model,
            "max_tokens": 256,
            "stream": False,
            "messages": [{"role": "user", "content": weather_q}],
            "tools": tools,
        }
        if tool_choice is not _TOOL_CHOICE_OMIT:
            body["tool_choice"] = tool_choice
        # default 与 must.tool_call 请求体相同：复用 sample，避免重复打 API
        if sample is None:
            sample = call(body, f"capability · tool_choice={label}")
        has_calls = _has_tool_calls(sample)
        ok_http = bool(sample.get("ok"))
        if expect_calls is True:
            passed = ok_http and has_calls
            msg = (
                "已发起 tool_calls"
                if passed
                else (f"HTTP/无调用失败: {sample.get('error') or 'missing tool_calls'}")
            )
        elif expect_calls is False:
            passed = ok_http and not has_calls
            msg = (
                "未调用工具（符合 none）"
                if passed
                else (f"失败: {sample.get('error') or '仍出现 tool_calls'}")
            )
        else:
            passed = ok_http
            msg = "HTTP 成功" if passed else f"失败: {sample.get('error')}"
        tool_branch_results[label] = {
            "passed": passed,
            "http_ok": ok_http,
            "has_tool_calls": has_calls,
            "error": sample.get("error"),
        }
        add_case(
            case_id=f"must.tool_choice_{label}",
            check_id=None,
            name=f"工具调用 · tool_choice={label}",
            severity="must",
            passed=passed,
            sample=sample,
            message=msg,
            checklist_item=f"tool_choice={label}",
            evidence={"has_tool_calls": has_calls},
            inputs=[{"label": label, "body": body}],
        )
        return sample

    run_tool_choice(
        "default",
        _TOOL_CHOICE_OMIT,
        expect_calls=None,
        sample=sample_tool_cap,
    )
    run_tool_choice("auto", "auto", expect_calls=None)
    run_tool_choice("required", "required", expect_calls=True)
    run_tool_choice("none", "none", expect_calls=False)

    # Function：可不过（官方思考模式下指定 function 会 400）
    body_fn = {
        "model": model,
        "max_tokens": 4096,
        "stream": False,
        "messages": [{"role": "user", "content": weather_q}],
        "tools": tools,
        "tool_choice": {
            "type": "function",
            "function": {"name": "get_weather"},
        },
    }
    sample_fn = call(body_fn, "capability · tool_choice=function")
    fn_passed = bool(sample_fn.get("ok")) and _has_tool_calls(sample_fn)
    add_case(
        case_id="optional.tool_choice_function",
        check_id=None,
        name="工具调用 · tool_choice=function",
        severity="optional",
        passed=fn_passed,
        sample=sample_fn,
        message=(
            "强制 function 可用"
            if fn_passed
            else f"官方不支持: {sample_fn.get('error') or 'no tool_calls'}"
        ),
        checklist_item="tool_choice=function（可选）",
        evidence={"has_tool_calls": _has_tool_calls(sample_fn)},
        inputs=[{"label": "function", "body": body_fn}],
    )

    # allowed_tools：必过 · 仅允许在给定工具子集内选择
    # 顶层 tools 含 get_weather + get_time，子集只允许 get_weather
    allowed_names = {"get_weather"}
    body_at = {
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
    sample_at = call(body_at, "capability · tool_choice=allowed_tools")
    names_at = _tool_call_names(sample_at)
    http_at = bool(sample_at.get("ok"))
    in_subset = all(n in allowed_names for n in names_at)
    at_passed = http_at and in_subset
    tool_branch_results["allowed_tools"] = {
        "passed": at_passed,
        "http_ok": http_at,
        "has_tool_calls": _has_tool_calls(sample_at),
        "tool_call_names": names_at,
        "error": sample_at.get("error"),
    }
    add_case(
        case_id="must.tool_choice_allowed_tools",
        check_id=None,
        name="工具调用 · tool_choice=allowed_tools",
        severity="must",
        passed=at_passed,
        sample=sample_at,
        message=(
            (f"子集内调用 {names_at}" if names_at else "HTTP 成功且未越出子集")
            if at_passed
            else (
                f"失败: {sample_at.get('error')}"
                if not http_at
                else f"调用越出子集: {names_at}"
            )
        ),
        checklist_item="tool_choice=allowed_tools",
        evidence={"tool_call_names": names_at, "allowed": sorted(allowed_names)},
        inputs=[{"label": "allowed_tools", "body": body_at}],
    )

    core_tool_labels = ("default", "auto", "required", "none", "allowed_tools")
    tool_choice_ok = all(tool_branch_results.get(x, {}).get("passed") for x in core_tool_labels)
    add_case(
        case_id="must.tool_choice",
        check_id="tool_choice",
        name="工具调用 · tool_choice 核心分支汇总",
        severity="must",
        passed=tool_choice_ok,
        sample=None,
        message=(
            "default/auto/required/none/allowed_tools 均通过"
            if tool_choice_ok
            else f"存在失败分支: { {k:v for k,v in tool_branch_results.items() if not v.get('passed')} }"
        ),
        checklist_item="tool_choice 核心分支汇总",
        evidence={"branches": tool_branch_results},
        inputs=[],
    )

    # ---------- 2.5 思考行为（K3 始终开启，不能关） ----------
    think_prompt = [{"role": "user", "content": "用两步说明 1+1 为什么等于 2。"}]
    thinking_variants: list[tuple[str, dict[str, Any], str]] = [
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
    thinking_evidence: dict[str, Any] = {}
    disable_closed = False
    for key, extra, policy in thinking_variants:
        body = {
            "model": model,
            "max_tokens": THINKING_MAX_TOKENS,
            "stream": False,
            "messages": think_prompt,
            **extra,
        }
        sample = call(body, f"capability · thinking · {key}", timeout=300)
        ev = _thinking_evidence(sample)
        if dry_run:
            ev = {
                "has_reasoning_content": True,
                "reasoning_tokens": 32,
                "thinking_active": True,
            }
        ev = {**ev, "k3_policy": policy}
        passed, msg = _judge_k3_thinking(sample, ev, policy=policy)
        if policy == "cannot_disable" and not passed:
            disable_closed = True
        thinking_evidence[key] = {
            "passed": passed,
            "http_ok": bool(sample.get("ok")),
            "has_reasoning": ev.get("has_reasoning_content"),
            "error": sample.get("error"),
            "k3_policy": policy,
        }
        add_case(
            case_id=f"must.thinking_{key}",
            check_id=None,
            name=f"思考 · {key}",
            severity="must",
            passed=passed,
            sample=sample,
            message=msg,
            checklist_item="思考行为（K3 不能关）",
            evidence=ev,
            inputs=[{"label": key, "body": body}],
        )

    # 默认思考
    body_think_default = {
        "model": model,
        "max_tokens": THINKING_MAX_TOKENS,
        "stream": False,
        "messages": think_prompt,
    }
    sample_td = call(body_think_default, "capability · thinking · default", timeout=300)
    ev_td = _thinking_evidence(sample_td)
    if dry_run:
        ev_td = {
            "has_reasoning_content": True,
            "reasoning_tokens": 32,
            "thinking_active": True,
        }
    ev_td = {**ev_td, "k3_policy": "always_on"}
    passed_td, msg_td = _judge_k3_thinking(sample_td, ev_td, policy="always_on")
    add_case(
        case_id="must.thinking_default",
        check_id=None,
        name="思考 · 默认行为（K3 始终开启）",
        severity="must",
        passed=passed_td,
        sample=sample_td,
        message=msg_td,
        checklist_item="默认思考",
        evidence=ev_td,
        inputs=[{"label": "default", "body": body_think_default}],
    )
    thinking_evidence["default"] = {
        "passed": passed_td,
        "has_reasoning": ev_td.get("has_reasoning_content"),
    }
    k3_ok = passed_td and not disable_closed
    add_case(
        case_id="must.thinking_switch",
        check_id="thinking_switch",
        name="思考 · K3 始终开启且不能关闭",
        severity="must",
        passed=k3_ok,
        sample=sample_td,
        message=(
            "K3 默认思考开启且关思考未生效"
            if k3_ok
            else (
                "默认未开启思考"
                if not passed_td
                else "关思考参数把思考关掉了（不符合 K3）"
            )
        ),
        checklist_item="K3 思考始终开启（官方不能关）",
        evidence=thinking_evidence,
        inputs=[],
    )

    # ---------- 2.6 结构化输出 ----------
    body_json_obj = {
        "model": model,
        "max_tokens": 4096,
        "stream": False,
        "response_format": {"type": "json_object"},
        "messages": [
            {
                "role": "user",
                "content": '输出 JSON：{"city":"杭州","temp":数字}，不要其它文字。',
            }
        ],
    }
    sample_jo = call(body_json_obj, "capability · json_object")
    parsed_jo = _parse_json_content(_content_text(sample_jo))
    jo_ok = bool(sample_jo.get("ok")) and parsed_jo is not None
    add_case(
        case_id="must.json_object",
        check_id=None,
        name="结构化输出 · JSON Object",
        severity="must",
        passed=jo_ok,
        sample=sample_jo,
        message="合法 JSON" if jo_ok else f"失败: {sample_jo.get('error') or '不可解析'}",
        checklist_item="JSON Object",
        evidence={"parsed": parsed_jo},
        inputs=[{"label": "json_object", "body": body_json_obj}],
    )

    schema = {
        "type": "object",
        "properties": {
            "city": {"type": "string"},
            "temp": {"type": "number"},
        },
        "required": ["city", "temp"],
        "additionalProperties": False,
    }
    body_json_schema = {
        "model": model,
        "max_tokens": 4096,
        "stream": False,
        "response_format": {
            "type": "json_schema",
            "json_schema": {
                "name": "weather_card",
                "schema": schema,
                "strict": True,
            },
        },
        "messages": [
            {
                "role": "user",
                "content": "给出杭州气温卡片，严格按 schema。",
            }
        ],
    }
    sample_js = call(body_json_schema, "capability · json_schema")
    parsed_js = _parse_json_content(_content_text(sample_js))
    js_ok = bool(sample_js.get("ok")) and isinstance(parsed_js, dict) and "city" in parsed_js
    add_case(
        case_id="must.json_schema",
        check_id=None,
        name="结构化输出 · JSON Schema",
        severity="must",
        passed=js_ok,
        sample=sample_js,
        message="符合 schema" if js_ok else f"失败: {sample_js.get('error') or '不符 schema'}",
        checklist_item="JSON Schema",
        evidence={"parsed": parsed_js},
        inputs=[{"label": "json_schema", "body": body_json_schema}],
    )
    structured_ok = jo_ok and js_ok
    add_case(
        case_id="must.structured_output",
        check_id="structured_output",
        name="结构化输出 · 汇总",
        severity="must",
        passed=structured_ok,
        sample=sample_js if not js_ok else sample_jo,
        message="json_object + json_schema 均通过" if structured_ok else "结构化输出未全部通过",
        checklist_item="结构化输出汇总",
        evidence={"json_object": jo_ok, "json_schema": js_ok},
        inputs=[],
    )

    # ---------- 2.8 reasoning_effort ----------
    # Chat Completions API 仅 low/high/max。勿引入其它产品线档位别名
    #（none→low、medium→high、xhigh→max 等）当作合法档位。
    levels = ("low", "high", "max")
    per_level: dict[str, Any] = {}
    all_ok = True
    last_sample: dict[str, Any] | None = None
    inputs_r: list[dict[str, Any]] = []
    effort_q = "用 1、2、3、4、5 各一次组成能被 11 整除的五位数，并简要说明。"
    for level in levels:
        body_r = {
            "model": model,
            "max_tokens": EFFORT_MAX_TOKENS,
            "stream": False,
            "reasoning_effort": level,
            "messages": [{"role": "user", "content": effort_q}],
        }
        sample_r = call(body_r, f"capability · reasoning_effort={level}", timeout=300)
        inputs_r.append({"label": f"reasoning_effort={level}", "body": body_r})
        if dry_run:
            rtok = {"low": 16, "high": 64, "max": 96}[level]
            body_out = sample_r["response"]["body"]
            body_out.setdefault("usage", {})["reasoning_tokens"] = rtok
            body_out["usage"]["completion_tokens_details"] = {"reasoning_tokens": rtok}
            msg = ((body_out.get("choices") or [{}])[0].get("message") or {})
            if isinstance(msg, dict):
                msg["reasoning_content"] = f"dry-run thinking {level}" * (
                    4 if level == "low" else 12 if level == "high" else 20
                )
        row = score_reasoning_effort_level(sample_r)
        per_level[level] = row
        all_ok = all_ok and bool(row["passed"])
        last_sample = sample_r
    differentiated = reasoning_effort_low_high_differentiated(
        per_level.get("low") or {}, per_level.get("high") or {}
    )
    if dry_run:
        differentiated = True
    effort_pass = bool(all_ok and differentiated)
    add_case(
        case_id="must.reasoning_effort",
        check_id="reasoning_effort",
        name="reasoning_effort 三档生效性",
        severity="must",
        passed=effort_pass,
        sample=last_sample,
        message=(
            "三档均有思考（reasoning_content 或 reasoning_tokens）且 low/high 可区分"
            if effort_pass
            else (
                "档位失败或未检测到思考（官方看 reasoning_content，不只看 usage.reasoning_tokens）"
                if not all_ok
                else "low/high 思考量无差异"
            )
        ),
        checklist_item="reasoning_effort low/high/max",
        evidence={"levels": per_level, "low_high_differentiated": differentiated},
        inputs=inputs_r,
    )

    if smoke:
        return cases

    # ---------- 建议：远程 url ----------
    for case_id, name, body, checklist in (
        (
            "recommend.video_url",
            "多模态视频 · video_url",
            {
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
            },
            "video_url 远程",
        ),
        (
            "recommend.image_url",
            "多模态图像 · image_url",
            {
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
            },
            "image_url 远程",
        ),
    ):
        sample = call(body, f"capability · {case_id}", timeout=300)
        passed, msg = _judge_optional_public_media_url(sample)
        add_case(
            case_id=case_id,
            check_id=None,
            name=name,
            severity="recommend",
            passed=passed,
            sample=sample,
            message=msg,
            checklist_item=checklist,
            evidence={
                "expect": "ok_or_official_reject_public_url",
                "unsupported_public_url": _is_unsupported_public_media_url(sample),
                "infra_auth_error": _is_auth_infra_error(sample),
            },
            inputs=[{"label": case_id, "body": body}],
        )

    # 2.9 审核滤网提示（不发敏感内容，仅记录声明项）
    add_case(
        case_id="note.content_filter",
        check_id=None,
        name="审核滤网（需关闭）",
        severity="recommend",
        passed=True,
        sample=None,
        message="请确认上游已关闭审核滤网；本脚本不主动探测敏感内容",
        checklist_item="审核滤网（需关闭，人工确认）",
        evidence={"action": "manual_confirm"},
        inputs=[],
    )

    return cases


def _thinking_evidence(sample: dict[str, Any] | None) -> dict[str, Any]:
    body = ((sample or {}).get("response") or {}).get("body")
    usage = extract_usage(body if isinstance(body, dict) else None)
    rtok = usage.get("reasoning_tokens")
    has_r = bool(_reasoning_text(sample))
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
        "has_reasoning_content": has_r,
        "reasoning_tokens": rtok,
        "thinking_active": has_r or (isinstance(rtok, int) and rtok > 0),
        "finish_reason": finish,
        "completion_tokens": completion,
        "max_tokens": max_tokens,
        "output_truncated": truncated,
    }


def _error_blob(sample: dict[str, Any]) -> str:
    parts = [str(sample.get("error") or "")]
    body = ((sample.get("response") or {}).get("body"))
    if body is not None:
        try:
            parts.append(json.dumps(body, ensure_ascii=False))
        except (TypeError, ValueError):
            parts.append(str(body))
    return " ".join(parts)


def _unsupported_label(sample: dict[str, Any]) -> str:
    blob = _error_blob(sample)
    if "routing_features_unclassified" in blob:
        return "routing_features_unclassified, 不支持"
    return f"不支持 · HTTP {sample.get('status')} · {sample.get('error')}"


def _is_auth_infra_error(sample: dict[str, Any] | None) -> bool:
    """鉴权/令牌类错误：不可据此判定参数接受、拒绝或不支持。"""
    if not isinstance(sample, dict):
        return False
    status = sample.get("status")
    try:
        code = int(status) if status is not None else None
    except (TypeError, ValueError):
        code = None
    blob = _error_blob(sample).lower()
    markers = (
        "invalid token",
        "unauthorized",
        "authentication",
        "unauthenticated",
        "invalid api key",
        "invalid_api_key",
        "api key not found",
        "incorrect api key",
        "not authenticated",
    )
    if code == 401:
        return True
    if any(m in blob for m in markers):
        return True
    if code == 403 and any(k in blob for k in ("token", "auth", "api key", "apikey", "api_key")):
        return True
    return False


def _is_transport_error(sample: dict[str, Any] | None) -> bool:
    """DNS / 超时 / 连不上：不能当成「参数被拒绝」。"""
    if not isinstance(sample, dict):
        return True
    if sample.get("status") is None:
        return True
    err = str(sample.get("error") or "").lower()
    markers = (
        "urlerror",
        "timed out",
        "timeout",
        "nodename",
        "name or service not known",
        "connection refused",
        "network is unreachable",
        "temporary failure in name resolution",
    )
    return any(m in err for m in markers)


def _is_unsupported_public_media_url(sample: dict[str, Any] | None) -> bool:
    """官方不支持公网 http(s) 图片/视频 URL，仅 base64 / ms://。

    上游若返回 4xx 并明确拒绝 remote/public/unsupported url，视为与官方一致。
    """
    if not isinstance(sample, dict) or sample.get("ok"):
        return False
    if _is_auth_infra_error(sample):
        return False
    status = sample.get("status")
    try:
        code = int(status) if status is not None else None
    except (TypeError, ValueError):
        code = None
    if code is None or code < 400 or code >= 500:
        return False
    blob = _error_blob(sample).lower()
    markers = (
        "unsupported video url",
        "unsupported image url",
        "unsupported url",
        "invalid video url",
        "invalid image url",
        "video url not supported",
        "image url not supported",
        "public url",
        "remote url",
        "http url not supported",
        "https url not supported",
        "url-formatted",
        "only support base64",
        "only supports base64",
        "ms://",
    )
    if any(m in blob for m in markers):
        return True
    # 泛化：4xx + (video|image) + url + (unsupport|invalid|not support)
    if ("video" in blob or "image" in blob) and "url" in blob:
        if any(k in blob for k in ("unsupport", "not support", "invalid", "not allowed")):
            return True
    return False


def _judge_optional_public_media_url(sample: dict[str, Any]) -> tuple[bool, str]:
    """可选公网 URL 用例：200 可用；官方式拒绝公网 URL 也算通过。"""
    if sample.get("ok"):
        return True, "可用（支持公网 URL）"
    if _is_auth_infra_error(sample):
        return False, _auth_infra_message(sample, context="公网媒体 URL")
    if _is_unsupported_public_media_url(sample):
        return True, (
            "上游拒绝公网 URL（与官方一致：仅 Image/Video_base64）"
            f" · HTTP {sample.get('status')}"
        )
    # 官方 K3 不支持 http(s) 远程 URL；部分上游仅返回泛化 4xx（如 upstream service error）。
    status = sample.get("status")
    try:
        code = int(status) if status is not None else None
    except (TypeError, ValueError):
        code = None
    if code is not None and 400 <= code < 500 and code not in (401, 403, 429):
        return True, (
            "上游拒绝公网 URL（官方仅支持 Image/Video_base64）"
            f" · HTTP {code}"
        )
    return False, f"不可用: {sample.get('error')}"


def _auth_infra_message(sample: dict[str, Any], *, context: str) -> str:
    return (
        f"鉴权/基础设施错误，无法判定{context}"
        f" · HTTP {sample.get('status')} · {sample.get('error')}"
    )


def _judge_param_accept(sample: dict[str, Any], *, label: str) -> tuple[bool, str]:
    if _is_auth_infra_error(sample):
        return False, _auth_infra_message(sample, context="参数是否被接受")
    if sample.get("ok"):
        if label == "基础请求":
            return True, "基础请求正常"
        return True, f"{label} 被接受"
    return False, f"{label} 被拒绝: {sample.get('error')}"


def _judge_param_reject(
    sample: dict[str, Any],
    *,
    key: str,
    val: Any,
) -> tuple[bool, str]:
    status = sample.get("status")
    if _is_auth_infra_error(sample):
        return False, _auth_infra_message(sample, context="参数拒绝")
    if sample.get("ok"):
        return False, f"应拒绝但请求成功 · {key}={val}"
    try:
        code = int(status) if status is not None else None
    except (TypeError, ValueError):
        code = None
    if code is not None and code >= 400:
        return True, f"已拒绝错误值 {key}={val} · HTTP {code}"
    return False, f"异常: {sample.get('error') or status}"


def _judge_k3_thinking(
    sample: dict[str, Any],
    ev: dict[str, Any],
    *,
    policy: str,
) -> tuple[bool, str]:
    """K3 思考判定（对齐 platform.kimi.ai：始终思考 + reasoning_effort）。"""
    if _is_transport_error(sample):
        return False, f"失败: {sample.get('error')}"
    if _is_auth_infra_error(sample):
        return False, _auth_infra_message(sample, context="思考行为")

    http_ok = bool(sample.get("ok"))
    trunc_hint = ""
    if ev.get("output_truncated"):
        trunc_hint = (
            f" · 疑似 max_tokens 截断（finish_reason={ev.get('finish_reason')}"
            f" · completion={ev.get('completion_tokens')}"
            f"/{ev.get('max_tokens')}）"
        )

    if policy == "always_on":
        if not http_ok:
            return False, f"失败: {sample.get('error')}"
        if not ev.get("thinking_active"):
            return False, f"默认未检测到思考（K3 应始终思考）{trunc_hint}"
        return True, f"默认开启思考 · reasoning_tokens={ev.get('reasoning_tokens')}"
    if policy == "cannot_disable":
        if not http_ok:
            return True, f"关思考被拒绝（符合 K3 不能关）· {_unsupported_label(sample)}"
        if ev.get("thinking_active"):
            return True, (
                "官方 K3 不能关思考 · 仍开启"
                f" reasoning_tokens={ev.get('reasoning_tokens')}"
            )
        return False, f"不符合 K3：关思考参数后思考被关闭{trunc_hint}"
    if policy == "official_disable_ok":
        # 与 test_functional.py 保持一致：
        # thinking.type=disabled 若被拒绝，或 HTTP 200 且无 reasoning_content，
        # 都按“与官方实测一致”处理。
        if not http_ok:
            return True, f"thinking.type 被拒绝 · {_unsupported_label(sample)}"
        if ev.get("thinking_active"):
            return True, (
                "仍开启思考（忽略 thinking.type）"
                f" · reasoning_tokens={ev.get('reasoning_tokens')}"
            )
        return True, f"与官方实测一致：HTTP 200 且无 reasoning_content{trunc_hint}"
    if not http_ok:
        return True, f"官方 K3 不使用该参数 · {_unsupported_label(sample)}"
    if not ev.get("thinking_active"):
        return False, f"HTTP 200 但未返回思考内容{trunc_hint}"
    return True, (
        "reasoning_content 存在，思考开启"
        f" · reasoning_tokens={ev.get('reasoning_tokens')}"
    )


def run_thinking_and_param_cases(
    model: str,
    *,
    dry_run: bool,
    print_request: bool,
    dump_dir: Path | None,
) -> list[dict[str, Any]]:
    """思考开关实际生效 + 采样参数约束。"""
    cases: list[dict[str, Any]] = []

    def call(body: dict[str, Any], label: str, *, timeout: float = 300.0) -> dict[str, Any]:
        if dry_run:
            return _dry_sample(model, body, reasoning=32)
        return post_chat(
            body,
            timeout=timeout,
            print_request=print_request,
            request_dump_dir=dump_dir,
            request_label=label,
        )

    def add(
        case_id: str,
        name: str,
        *,
        passed: bool,
        sample: dict[str, Any] | None,
        message: str,
        checklist_item: str,
        evidence: dict[str, Any] | None = None,
        inputs: list[dict[str, Any]] | None = None,
    ) -> None:
        cases.append(
            {
                "case_id": case_id,
                "check_id": None,
                "name": name,
                "severity": "must",
                "passed": passed,
                "sample": sample,
                "message": message,
                "evidence": evidence or {},
                "checklist_item": checklist_item,
                "inputs": inputs or [],
                "suite": SUITE_THINKING_PARAM,
            }
        )

    think_msg = [{"role": "user", "content": THINK_PROMPT}]

    def think_body(**extra: Any) -> dict[str, Any]:
        return {
            "model": model,
            "max_tokens": THINKING_MAX_TOKENS,
            "stream": False,
            "messages": think_msg,
            **extra,
        }

    def dry_think(body: dict[str, Any], *, on: bool) -> dict[str, Any]:
        sample = _dry_sample(model, body, reasoning=32 if on else 0)
        sample["status"] = 200
        msg = sample["response"]["body"]["choices"][0]["message"]
        if on:
            msg["reasoning_content"] = "dry-run thinking"
            msg["content"] = ""
        else:
            msg["content"] = "1+1=2"
        return sample

    # 默认：应开启
    think_variants: list[tuple[str, str, dict[str, Any], str]] = [
        ("thinking_default_on", "思考 · 默认行为（K3 始终开启）", {}, "always_on"),
        (
            "enable_thinking_true_active",
            "思考 · enable_thinking=true（非官方参数）",
            {"enable_thinking": True},
            "unofficial",
        ),
        (
            "enable_thinking_false_effective",
            "思考 · enable_thinking=false（K3 不能关）",
            {"enable_thinking": False},
            "cannot_disable",
        ),
        (
            "thinking_type_disabled_effective",
            "思考 · thinking.type=disabled（K3 不支持 thinking，应拒绝或仍思考）",
            {"thinking": {"type": "disabled"}},
            "official_disable_ok",
        ),
        (
            "thinking_type_enabled_active",
            "思考 · thinking.type=enabled（K3 无此参数）",
            {"thinking": {"type": "enabled"}},
            "unofficial",
        ),
        (
            "chat_template_kwargs_enable_thinking_on",
            "思考 · chat_template_kwargs.enable_thinking=true（非官方参数）",
            {"chat_template_kwargs": {"enable_thinking": True}},
            "unofficial",
        ),
        (
            "chat_template_kwargs_enable_thinking_off",
            "思考 · chat_template_kwargs.enable_thinking=false（K3 不能关）",
            {"chat_template_kwargs": {"enable_thinking": False}},
            "cannot_disable",
        ),
        (
            "chat_template_kwargs_thinking_on",
            "思考 · chat_template_kwargs.thinking=true（非官方参数）",
            {"chat_template_kwargs": {"thinking": True}},
            "unofficial",
        ),
        (
            "chat_template_kwargs_thinking_off",
            "思考 · chat_template_kwargs.thinking=false（K3 不能关）",
            {"chat_template_kwargs": {"thinking": False}},
            "cannot_disable",
        ),
    ]
    for cid, name, extra, policy in think_variants:
        body = think_body(**extra)
        sample = dry_think(body, on=True) if dry_run else call(body, f"thinking-param · {cid}")
        ev = _thinking_evidence(sample)
        if dry_run:
            ev = {
                "has_reasoning_content": True,
                "reasoning_tokens": 32,
                "thinking_active": True,
            }
        ev = {
            **ev,
            "k3_policy": policy,
            "kind": "chat_template_kwargs" if "chat_template_kwargs" in extra else "",
        }
        passed, msg = _judge_k3_thinking(sample, ev, policy=policy)
        if _is_auth_infra_error(sample):
            ev["infra_auth_error"] = True
        elif not sample.get("ok"):
            ev["unsupported"] = True
            ev["unsupported_label"] = _unsupported_label(sample)
        add(
            cid,
            name,
            passed=passed,
            sample=sample,
            message=msg,
            checklist_item="思考实际生效",
            evidence=ev,
            inputs=[{"label": cid, "body": body}],
        )

    def param_body(**extra: Any) -> dict[str, Any]:
        return {
            "model": model,
            "max_tokens": 32,
            "stream": False,
            "messages": [{"role": "user", "content": PARAM_PROMPT}],
            **extra,
        }

    s_omit = call(param_body(), "thinking-param · omit sampling", timeout=180) if not dry_run else _dry_sample(
        model, param_body(), reasoning=0
    )
    omit_pass, omit_msg = _judge_param_accept(s_omit, label="基础请求")
    add(
        "param_omit_sampling",
        "参数约束 · 不传采样参数（应接受）",
        passed=omit_pass,
        sample=s_omit,
        message=omit_msg,
        checklist_item="参数约束",
        evidence={
            "expect": "accept",
            "infra_auth_error": _is_auth_infra_error(s_omit),
        },
        inputs=[{"label": "omit", "body": param_body()}],
    )

    for key, val in FIXED_SAMPLING.items():
        body = param_body(**{key: val})
        sample = (
            _dry_sample(model, body, reasoning=0)
            if dry_run
            else call(body, f"thinking-param · fixed {key}", timeout=180)
        )
        passed, msg = _judge_param_accept(sample, label=f"固定值 {key}={val}")
        add(
            f"param_fixed_{key}",
            f"参数约束 · {key}={val}（官方固定值，应接受）",
            passed=passed,
            sample=sample,
            message=msg,
            checklist_item="参数约束",
            evidence={
                "param": key,
                "value": val,
                "expect": "accept",
                "infra_auth_error": _is_auth_infra_error(sample),
            },
            inputs=[{"label": key, "body": body}],
        )

    reject_cases: list[tuple[str, str, Any]] = [
        ("temperature_1_1", "temperature", 1.1),
        ("temperature_2_0", "temperature", 2.0),
        ("temperature_neg", "temperature", -0.1),
        ("temperature_0_6", "temperature", 0.6),
        ("top_p_0_8", "top_p", 0.8),
        ("presence_penalty_0_5", "presence_penalty", 0.5),
        ("frequency_penalty_0_5", "frequency_penalty", 0.5),
    ]
    for cid_suffix, key, val in reject_cases:
        body = param_body(**{key: val})
        if dry_run:
            sample = {
                "ok": False,
                "status": 400,
                "elapsed_ms": 1,
                "error": f"HTTP 400 · invalid {key}",
                "request": {"url": chat_url(), "body": body},
                "response": {
                    "body": {
                        "error": {
                            "message": f"{key} cannot be modified",
                            "type": "invalid_request_error",
                        }
                    }
                },
            }
        else:
            sample = call(body, f"thinking-param · reject {key}={val}", timeout=180)
        status = sample.get("status")
        passed, msg = _judge_param_reject(sample, key=key, val=val)
        add(
            f"param_reject_{cid_suffix}",
            f"参数约束 · {key}={val}（应拒绝）",
            passed=passed,
            sample=sample,
            message=msg,
            checklist_item="参数约束",
            evidence={
                "param": key,
                "value": val,
                "expect": "reject",
                "http_status": status,
                "infra_auth_error": _is_auth_infra_error(sample),
            },
            inputs=[{"label": cid_suffix, "body": body}],
        )

    return cases


# ---------------------------------------------------------------------------
# Focus groups（失败重测同源用例）
# ---------------------------------------------------------------------------

FOCUS_GROUPS = (
    "reasoning_effort",
    "param_reject",
)

FOCUS_GROUP_HELP = {
    "reasoning_effort": "must.reasoning_effort（low/high/max 可区分）",
    "param_reject": "采样参数非法值应 4xx（temperature/top_p/penalty）",
}

PARAM_REJECT_CASES: list[tuple[str, str, Any]] = [
    ("temperature_1_1", "temperature", 1.1),
    ("temperature_2_0", "temperature", 2.0),
    ("temperature_neg", "temperature", -0.1),
    ("temperature_0_6", "temperature", 0.6),
    ("top_p_0_8", "top_p", 0.8),
    ("presence_penalty_0_5", "presence_penalty", 0.5),
    ("frequency_penalty_0_5", "frequency_penalty", 0.5),
]


def _want_focus_case(case_id: str, selected: set[str] | None) -> bool:
    if selected is None:
        return True
    return case_id in selected


def run_focus_cases(
    model: str,
    *,
    dry_run: bool,
    print_request: bool,
    dump_dir: Path | None,
    groups: set[str],
    case_filter: set[str] | None = None,
    run_source: str = "focus · test_kimi_k3_models.py",
    effort_max_tokens: int = EFFORT_MAX_TOKENS,
) -> list[dict[str, Any]]:
    """运行失败重测关注组（与主套件口径一致，可按 groups/case_filter 裁剪）。

    effort_max_tokens 默认与 EFFORT_MAX_TOKENS 一致：原报告 max_tokens=512 时
    三档均打满 reasoning，无法区分 low/high；抬高上限以便观测区分度。
    """
    cases: list[dict[str, Any]] = []

    def call(body: dict[str, Any], label: str, timeout: float = 300.0) -> dict[str, Any]:
        if dry_run:
            return _dry_sample(model, body, reasoning=32)
        return post_chat(
            body,
            timeout=timeout,
            print_request=print_request,
            request_dump_dir=dump_dir,
            request_label=label,
        )

    def add(
        *,
        case_id: str,
        name: str,
        severity: str,
        passed: bool,
        sample: dict[str, Any] | None,
        message: str,
        checklist_item: str,
        suite: str,
        evidence: dict[str, Any] | None = None,
        inputs: list[dict[str, Any]] | None = None,
    ) -> None:
        cases.append(
            {
                "case_id": case_id,
                "check_id": "reasoning_effort" if case_id == "must.reasoning_effort" else None,
                "name": name,
                "severity": severity,
                "passed": passed,
                "sample": sample,
                "message": message,
                "evidence": evidence or {},
                "checklist_item": checklist_item,
                "inputs": inputs or [],
                "suite": suite,
                "source": {"run_source": run_source, "script": "test_kimi_k3_models.py"},
            }
        )

    if "reasoning_effort" in groups and _want_focus_case(
        "must.reasoning_effort", case_filter
    ):
        # API 仅 low/high/max；禁止 其它产品线 映射口径
        levels = ("low", "high", "max")
        per_level: dict[str, Any] = {}
        all_ok = True
        last_sample: dict[str, Any] | None = None
        inputs_r: list[dict[str, Any]] = []
        effort_q = "用 1、2、3、4、5 各一次组成能被 11 整除的五位数，并简要说明。"
        for level in levels:
            body_r = {
                "model": model,
                "max_tokens": int(effort_max_tokens),
                "stream": False,
                "reasoning_effort": level,
                "messages": [{"role": "user", "content": effort_q}],
            }
            sample_r = call(body_r, f"focus · reasoning_effort={level}", timeout=300)
            inputs_r.append({"label": f"reasoning_effort={level}", "body": body_r})
            if dry_run:
                rtok = {"low": 16, "high": 64, "max": 96}[level]
                body_out = sample_r["response"]["body"]
                body_out.setdefault("usage", {})["reasoning_tokens"] = rtok
                body_out["usage"]["completion_tokens_details"] = {"reasoning_tokens": rtok}
                msg = ((body_out.get("choices") or [{}])[0].get("message") or {})
                if isinstance(msg, dict):
                    msg["reasoning_content"] = f"dry-run thinking {level}" * (
                        4 if level == "low" else 12 if level == "high" else 20
                    )
            row = score_reasoning_effort_level(sample_r)
            per_level[level] = row
            all_ok = all_ok and bool(row["passed"])
            last_sample = sample_r
        differentiated = reasoning_effort_low_high_differentiated(
            per_level.get("low") or {}, per_level.get("high") or {}
        )
        if dry_run:
            differentiated = True
        effort_pass = bool(all_ok and differentiated)
        add(
            case_id="must.reasoning_effort",
            name="reasoning_effort 三档生效性",
            severity="must",
            passed=effort_pass,
            sample=last_sample,
            message=(
                "三档均有思考（reasoning_content 或 reasoning_tokens）且 low/high 可区分"
                if effort_pass
                else (
                    "档位失败或未检测到思考（官方看 reasoning_content，不只看 usage.reasoning_tokens）"
                    if not all_ok
                    else "low/high 思考量无差异"
                )
            ),
            checklist_item="reasoning_effort low/high/max",
            suite=SUITE_FUNCTIONAL,
            evidence={
                "levels": per_level,
                "low_high_differentiated": differentiated,
                "effort_max_tokens": int(effort_max_tokens),
            },
            inputs=inputs_r,
        )

    if "param_reject" in groups:
        def param_body(**extra: Any) -> dict[str, Any]:
            return {
                "model": model,
                "max_tokens": 32,
                "stream": False,
                "messages": [{"role": "user", "content": PARAM_PROMPT}],
                **extra,
            }

        for cid_suffix, key, val in PARAM_REJECT_CASES:
            case_id = f"param_reject_{cid_suffix}"
            if not _want_focus_case(case_id, case_filter):
                continue
            body = param_body(**{key: val})
            if dry_run:
                sample = {
                    "ok": False,
                    "status": 400,
                    "elapsed_ms": 1,
                    "error": f"HTTP 400 · invalid {key}",
                    "request": {"url": chat_url(), "body": body},
                    "response": {
                        "body": {
                            "error": {
                                "message": f"{key} cannot be modified",
                                "type": "invalid_request_error",
                            }
                        }
                    },
                }
            else:
                sample = call(body, f"focus · reject {key}={val}", timeout=180)
            status = sample.get("status")
            passed, msg = _judge_param_reject(sample, key=key, val=val)
            add(
                case_id=case_id,
                name=f"参数约束 · {key}={val}（应拒绝）",
                severity="must",
                passed=passed,
                sample=sample,
                message=msg,
                checklist_item="参数约束",
                suite=SUITE_THINKING_PARAM,
                evidence={
                    "param": key,
                    "value": val,
                    "expect": "reject",
                    "http_status": status,
                    "infra_auth_error": _is_auth_infra_error(sample),
                },
                inputs=[{"label": cid_suffix, "body": body}],
            )

    return cases


def _suite_of(c: dict[str, Any]) -> str:
    return c.get("suite") or SUITE_FUNCTIONAL


def _cases_by_suite(caps: list[dict[str, Any]], suite: str) -> list[dict[str, Any]]:
    return [c for c in caps if _suite_of(c) == suite]


def _thinking_param_response_model(case: dict[str, Any]) -> str | None:
    sample = case.get("sample") or {}
    body = ((sample.get("response") or {}).get("body")) if isinstance(sample, dict) else None
    if body is None:
        body = case.get("response_body")
    if isinstance(body, dict) and body.get("model") is not None:
        text = str(body.get("model")).strip()
        return text or None
    return None


def _summarize_thinking_param_models(
    cases: list[dict[str, Any]],
    *,
    requested_model: str,
) -> dict[str, Any]:
    by_model: dict[str, list[str]] = {}
    missing: list[str] = []
    for c in cases:
        cid = str(c.get("case_id") or "")
        model = _thinking_param_response_model(c)
        if model is None:
            missing.append(cid)
            continue
        by_model.setdefault(model, []).append(cid)
    unique = sorted(by_model.keys(), key=lambda m: (-len(by_model[m]), m))
    inconsistent = len(unique) > 1
    consistent = len(unique) == 1
    warning = None
    consistency_status = "unknown"
    consistency_message = "无响应 model 字段，无法判定一致性"
    if inconsistent:
        listed = " · ".join(f"`{m}`×{len(by_model[m])}" for m in unique)
        warning = (
            f"返回模型不一致（{len(unique)} 种）：{listed}。"
            "请排查上游路由/中转是否混入非目标模型。"
        )
        consistency_status = "fail"
        consistency_message = warning
    elif consistent:
        consistency_status = "pass"
        consistency_message = f"模型一致性通过 · 仅一种响应 model：`{unique[0]}`"
    return {
        "requested_model": requested_model,
        "unique_models": unique,
        "unique_count": len(unique),
        "inconsistent": inconsistent,
        "consistent": consistent,
        "consistency_status": consistency_status,
        "consistency_message": consistency_message,
        "warning": warning,
        "by_model": [
            {"model": m, "count": len(by_model[m]), "case_ids": by_model[m]}
            for m in unique
        ],
        "missing_model_case_ids": missing,
        "missing_model_count": len(missing),
    }


def _thinking_param_judgment(
    cases: list[dict[str, Any]],
    *,
    requested_model: str | None = None,
) -> dict[str, Any]:
    total = len(cases)
    passed = sum(1 for c in cases if c.get("passed"))
    req = requested_model or get_model()
    return {
        "passed": passed,
        "total": total,
        "verdict": "pass" if total == 0 or passed == total else "fail",
        "summary": f"必过 {passed}/{total}" if total else "未执行",
        "response_models": _summarize_thinking_param_models(cases, requested_model=req),
    }


def _print_capability_logs(
    caps: list[dict[str, Any]],
    *,
    requested_model: str | None = None,
) -> None:
    req = requested_model or (DEFAULT_MODELS[0] if DEFAULT_MODELS else "kimi-k3")
    for suite, title in (
        (SUITE_FUNCTIONAL, SUITE_LABELS[SUITE_FUNCTIONAL]),
        (SUITE_THINKING_PARAM, SUITE_LABELS[SUITE_THINKING_PARAM]),
        (SUITE_CACHE, SUITE_LABELS[SUITE_CACHE]),
    ):
        subset = _cases_by_suite(caps, suite)
        if not subset:
            continue
        n_pass = sum(1 for c in subset if c.get("passed"))
        print(f"    ---- {title} · {n_pass}/{len(subset)} ----", flush=True)
        for c in subset:
            flag = _cap_result_flag(c)
            print(
                f"      [{c.get('severity')}] {flag} {c['case_id']} · {c.get('message')}",
                flush=True,
            )
        if suite == SUITE_THINKING_PARAM:
            rm = _summarize_thinking_param_models(subset, requested_model=req)
            if rm.get("by_model"):
                print(
                    "      返回模型: "
                    + " · ".join(
                        f"{item['model']}×{item['count']}" for item in rm["by_model"]
                    ),
                    flush=True,
                )
            if rm.get("consistency_message"):
                print(f"      {rm['consistency_message']}", flush=True)



# ---------------------------------------------------------------------------
# Prefix Cache 命中率（预热 + 测量轮）
# ---------------------------------------------------------------------------

DEFAULT_PREFIX_TOKENS = 2048
DEFAULT_MEASURE_ROUNDS = 5
SMOKE_PREFIX_TOKENS = 1024
SMOKE_MEASURE_ROUNDS = 2
CACHE_MAX_TOKENS = 64
CHARS_PER_TOKEN_EST = 4

FILLER_SENTENCE = (
    "This deterministic filler sentence is repeated to build a long stable "
    "prefix for prompt cache hit-rate measurement across providers. "
)


def make_nonce() -> str:
    return f"{int(time.time() * 1000):x}-{uuid.uuid4().hex[:6]}"


def build_cache_long_text(nonce: str, target_tokens: int) -> str:
    """构造 cache_long_text：一次探针内固定；下次探针换 nonce。"""
    target_chars = max(1, int(target_tokens)) * CHARS_PER_TOKEN_EST
    s = (
        f"[cache-hit-test {nonce}] You are a helpful assistant. "
        "Context document follows. "
    )
    while len(s) < target_chars:
        s += FILLER_SENTENCE
    return s


# 兼容旧名
build_prefix = build_cache_long_text


def suffix_of() -> str:
    """每条请求变化的短后缀（随机数）。"""
    return f"简洁一点，随机数={random.randint(100_000_000, 999_999_999)}"


def build_chat_body(
    model: str,
    *,
    long_text: str,
    suffix: str,
) -> dict[str, Any]:
    """缓存探针请求体：单条 user + 两段 text（长文固定 / 随机数每条变）+ 流式。"""
    return {
        "model": model,
        "max_tokens": CACHE_MAX_TOKENS,
        "stream": True,
        "stream_options": {"include_usage": True},
        "messages": [
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": long_text},
                    {"type": "text", "text": suffix},
                ],
            }
        ],
    }


def usage_of_chat(resp_body: dict[str, Any] | None) -> dict[str, Any]:
    """对齐 cacheUsageOf(chat)：cacheRead / totalPrompt。"""
    u = extract_usage(resp_body if isinstance(resp_body, dict) else None)
    cache_read = u.get("cached_tokens")
    if cache_read is not None:
        try:
            cache_read = int(cache_read)
        except (TypeError, ValueError):
            cache_read = None
    prompt = u.get("prompt_tokens")
    try:
        prompt_i = int(prompt) if prompt is not None else None
    except (TypeError, ValueError):
        prompt_i = None
    # 字段缺失：usage 里完全没有 cached / details 时标记 False（与「返回 0」区分）
    field_present = False
    if isinstance(resp_body, dict):
        usage = resp_body.get("usage") or {}
        details = usage.get("prompt_tokens_details") or usage.get("input_tokens_details") or {}
        if any(
            k in usage
            for k in ("cached_tokens", "cache_read_input_tokens", "prompt_cache_hit_tokens")
        ):
            field_present = True
        if isinstance(details, dict) and (
            "cached_tokens" in details or "cache_read_tokens" in details
        ):
            field_present = True
    if cache_read is not None:
        field_present = True
    return {
        "input": prompt_i,
        "output": u.get("completion_tokens"),
        "cache_read": cache_read if field_present else None,
        "cache_write": None,
        "total_prompt": prompt_i,
        "field_present": field_present,
    }


def _error_blob(sample: dict[str, Any]) -> str:
    parts: list[str] = []
    if sample.get("error"):
        parts.append(str(sample["error"]))
    body = ((sample.get("response") or {}).get("body")) or {}
    try:
        parts.append(json.dumps(body, ensure_ascii=False))
    except Exception:
        parts.append(str(body))
    return "\n".join(parts)


def truncate_for_log(body: dict[str, Any], *, keep: int = 200) -> dict[str, Any]:
    """长前缀截断，避免 inputs/报告膨胀。"""

    def walk(v: Any) -> Any:
        if isinstance(v, str):
            if len(v) > keep * 2:
                return f"{v[:keep]} …（已截断，共 {len(v)} 字符）"
            return v
        if isinstance(v, list):
            return [walk(x) for x in v]
        if isinstance(v, dict):
            return {k: walk(x) for k, x in v.items()}
        return v

    return walk(body)  # type: ignore[return-value]


def compute_metrics(rounds: list[dict[str, Any]]) -> dict[str, Any]:
    """对齐 cacheComputeMetrics。"""
    ok_measured = [r for r in rounds if not r.get("warmup") and r.get("status") == "ok"]
    failed = sum(1 for r in rounds if not r.get("warmup") and r.get("status") == "error")
    hits = [r for r in ok_measured if r.get("hit")]
    misses = [r for r in ok_measured if not r.get("hit")]
    saved = sum(int((r.get("usage") or {}).get("cache_read") or 0) for r in ok_measured)
    total_prompt_sum = sum(
        int((r.get("usage") or {}).get("total_prompt") or 0) for r in ok_measured
    )
    warmup = next((r for r in rounds if r.get("warmup") and r.get("status") == "ok"), None)

    def avg_ms(rows: list[dict[str, Any]]) -> int | None:
        xs = [int(r["duration_ms"]) for r in rows if r.get("duration_ms")]
        return int(round(sum(xs) / len(xs))) if xs else None

    measured = len(ok_measured)
    hit_count = len(hits)
    return {
        "measured": measured,
        "failed_rounds": failed,
        "hit_count": hit_count,
        "hit_rate": (hit_count / measured) if measured else None,
        "coverage": (saved / total_prompt_sum) if measured and total_prompt_sum > 0 else None,
        "saved_tokens": saved,
        "cache_write_tokens": 0,
        "field_missing": sum(
            1
            for r in ok_measured
            if not (r.get("usage") or {}).get("field_present")
            and (r.get("usage") or {}).get("cache_read") is None
        ),
        "warmup_ms": warmup.get("duration_ms") if warmup else None,
        "hit_avg_ms": avg_ms(hits),
        "miss_avg_ms": avg_ms(misses),
    }


def verdict_of(metrics: dict[str, Any], *, status: str, error: str | None) -> dict[str, Any]:
    """对齐 cacheVerdictOf；再映射为脚本 pass/fail。"""
    if status == "error":
        text = f"测试未完成：{error or '预热请求失败'}"
        return {"tone": "err", "text": text, "verdict": "fail"}
    if status == "stopped":
        return {"tone": "warn", "text": "测试已停止，以下为已完成轮次。", "verdict": "fail"}
    measured = int(metrics.get("measured") or 0)
    if not measured:
        return {
            "tone": "err",
            "text": "没有成功的测量轮次，无法计算命中率。",
            "verdict": "fail",
        }
    field_missing = int(metrics.get("field_missing") or 0)
    if field_missing == measured:
        return {
            "tone": "warn",
            "text": (
                "渠道未返回缓存字段（usage.prompt_tokens_details.cached_tokens），"
                "无法判定命中。"
            ),
            "verdict": "fail",
        }
    rate = float(metrics.get("hit_rate") or 0.0)
    coverage = metrics.get("coverage")
    hit_count = int(metrics.get("hit_count") or 0)
    if rate >= 1.0:
        cov = float(coverage or 0.0)
        if cov >= 0.8:
            return {
                "tone": "ok",
                "text": f"全部命中 · 覆盖率 {cov * 100:.1f}%",
                "verdict": "pass",
            }
        return {
            "tone": "warn",
            "text": f"全部命中，但 Token 覆盖率仅 {(coverage or 0) * 100:.1f}%",
            "verdict": "pass",
        }
    if rate > 0:
        return {
            "tone": "warn",
            "text": f"部分命中（{hit_count}/{measured} 轮）",
            "verdict": "pass" if rate >= 0.6 else "fail",
        }
    return {"tone": "err", "text": "全部未命中", "verdict": "fail"}


def run_cache_probe(
    model: str,
    *,
    measure_rounds: int = DEFAULT_MEASURE_ROUNDS,
    prefix_tokens: int = DEFAULT_PREFIX_TOKENS,
    dry_run: bool = False,
    nonce: str | None = None,
    print_request: bool = False,
    dump_dir: Path | None = None,
) -> dict[str, Any]:
    """执行「预热 + N 轮测量」闭环。

    约定（与缓存自测图示一致）:
      - 长文 cache_long_text：一次探针内固定；下次探针换 nonce
      - 短后缀「简洁一点，随机数=…」：每条请求都换
      - 流式 Chat Completions：stream + stream_options.include_usage
      - messages: 单条 user，content 为两段 type=text
    """
    if measure_rounds < 1:
        raise ValueError("measure_rounds 至少为 1")
    prefix_tokens = max(256, min(32000, int(prefix_tokens)))
    measure_rounds = max(1, min(20, int(measure_rounds)))

    run_id = str(uuid.uuid4())
    nonce_v = nonce or make_nonce()
    long_text = build_cache_long_text(nonce_v, prefix_tokens)
    rounds: list[dict[str, Any]] = []
    samples: list[dict[str, Any]] = []
    status: str = "ok"
    aborted_reason: str | None = None

    def do_round(round_i: int) -> dict[str, Any]:
        warmup = round_i == 0
        label = "预热" if warmup else f"测量 #{round_i}"
        suffix = suffix_of()
        body = build_chat_body(model, long_text=long_text, suffix=suffix)

        def call_once(b: dict[str, Any], tag: str) -> dict[str, Any]:
            if dry_run:
                # 预热未命中；测量轮命中
                _log_request_start(f"cache · {tag}")
                cached = 0 if round_i == 0 else max(1, prefix_tokens - 52)
                prompt = max(cached + 52, prefix_tokens + 20)
                sample = {
                    "ok": True,
                    "status": 200,
                    "elapsed_ms": 12.0 if round_i == 0 else 8.0,
                    "error": None,
                    "request": {"url": f"{get_base_url()}/chat/completions", "body": b},
                    "response": {
                        "body": {
                            "stream": True,
                            "chunk_count": 3,
                            "saw_done": True,
                            "model": model,
                            "choices": [
                                {"message": {"role": "assistant", "content": "OK"}}
                            ],
                            "usage": {
                                "prompt_tokens": prompt,
                                "completion_tokens": 1,
                                "total_tokens": prompt + 1,
                                "prompt_tokens_details": {"cached_tokens": cached},
                            },
                            "content": "OK",
                        }
                    },
                    "stream_meta": {"chunk_count": 3, "saw_done": True},
                }
                _log_request_done(sample, f"cache · {tag}")
                return sample
            _log_request_start(f"cache · {tag}")
            sample = post_chat_stream(
                b,
                timeout=180.0,
                print_request=print_request,
                request_dump_dir=dump_dir,
                request_label=f"cache · {tag}",
            )
            _log_request_done(sample, f"cache · {tag}")
            return sample

        sample = call_once(body, label)

        resp_body = ((sample.get("response") or {}).get("body")) or {}
        usage = usage_of_chat(resp_body if isinstance(resp_body, dict) else None)
        if dry_run:
            usage["field_present"] = True
        http_ok = bool(sample.get("ok"))
        cache_read = usage.get("cache_read")
        hit = http_ok and isinstance(cache_read, int) and cache_read > 0
        row = {
            "round": round_i,
            "warmup": warmup,
            "label": label,
            "status": "ok" if http_ok else "error",
            "http_status": sample.get("status"),
            "duration_ms": (
                int(round(float(sample["elapsed_ms"])))
                if sample.get("elapsed_ms") is not None
                else None
            ),
            "usage": usage,
            "hit": hit,
            "error": None if http_ok else (sample.get("error") or "request failed"),
            "suffix": suffix,
        }
        sample["cache_meta"] = {
            "round": round_i,
            "warmup": warmup,
            "label": label,
            "hit": hit,
            "cache_read": cache_read,
            "total_prompt": usage.get("total_prompt"),
            "field_present": usage.get("field_present"),
            "prefix_chars": len(long_text),
            "prefix_tokens_target": prefix_tokens,
            "suffix": suffix,
        }
        samples.append(sample)
        return row

    # 第 0 轮：预热。失败则终止。
    warmup_row = do_round(0)
    rounds.append(warmup_row)
    if warmup_row["status"] == "error":
        status = "error"
        aborted_reason = warmup_row.get("error")
    else:
        for i in range(1, measure_rounds + 1):
            rounds.append(do_round(i))

    metrics = compute_metrics(rounds)
    v = verdict_of(metrics, status=status, error=aborted_reason)
    judgment = {
        **metrics,
        "verdict": v["verdict"],
        "tone": v["tone"],
        "summary": v["text"],
        "prompt_cache_key_dropped": False,
        "aborted_reason": aborted_reason,
        "rounds": rounds,
        "checks": [
            {
                "id": "warmup_ok",
                "name": "预热写缓存（HTTP 成功）",
                "passed": rounds[0]["status"] == "ok" if rounds else False,
                "detail": rounds[0].get("error") if rounds else "无预热",
            },
            {
                "id": "hit_rate",
                "name": "请求级命中率",
                "passed": (metrics.get("hit_rate") or 0) >= 0.6,
                "detail": (
                    f"{metrics.get('hit_count')}/{metrics.get('measured')} · "
                    f"rate={None if metrics.get('hit_rate') is None else round(metrics['hit_rate'] * 100, 1)}%"
                ),
            },
            {
                "id": "cache_field",
                "name": "返回缓存字段",
                "passed": int(metrics.get("field_missing") or 0)
                < max(int(metrics.get("measured") or 0), 1),
                "detail": f"field_missing={metrics.get('field_missing')}",
            },
        ],
    }
    return {
        "run_id": run_id,
        "nonce": nonce_v,
        "model": model,
        "prefix_tokens": prefix_tokens,
        "measure_rounds": measure_rounds,
        "prefix_chars": len(long_text),
        "prompt_cache_key": None,
        "prompt_cache_key_dropped": False,
        "samples": samples,
        "judgment": judgment,
        "aborted_reason": aborted_reason,
    }



def run_cache_hit_cases(
    model: str,
    *,
    dry_run: bool,
    smoke: bool,
    print_request: bool = False,
    dump_dir: Path | None = None,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """把 缓存探针结果落成能力用例（SUITE_CACHE）。"""
    prefix_tokens = SMOKE_PREFIX_TOKENS if smoke else DEFAULT_PREFIX_TOKENS
    measure_rounds = SMOKE_MEASURE_ROUNDS if smoke else DEFAULT_MEASURE_ROUNDS
    print(f"    ---- {SUITE_LABELS[SUITE_CACHE]} ----", flush=True)
    print(
        f"    → 开始 must.cache_hit_rate · 预热1 + 测量{measure_rounds}"
        f" · 前缀≈{prefix_tokens}token",
        flush=True,
    )
    probe = run_cache_probe(
        model,
        measure_rounds=measure_rounds,
        prefix_tokens=prefix_tokens,
        dry_run=dry_run,
        print_request=print_request,
        dump_dir=dump_dir,
    )
    j = probe.get("judgment") or {}
    cases: list[dict[str, Any]] = []
    for rd in j.get("rounds") or []:
        cid = f"cache.round_{rd.get('round')}"
        name = (
            "缓存 · 预热写缓存"
            if rd.get("warmup")
            else f"缓存 · 测量轮 #{rd.get('round')}"
        )
        usage = rd.get("usage") or {}
        passed = rd.get("status") == "ok" and (
            bool(rd.get("warmup")) or bool(rd.get("hit"))
        )
        # 预热：HTTP 成功即过；测量：需命中
        if rd.get("warmup"):
            passed = rd.get("status") == "ok"
            msg = (
                f"预热成功 · cache_read={usage.get('cache_read')}"
                if passed
                else f"预热失败: {rd.get('error')}"
            )
        else:
            passed = bool(rd.get("hit"))
            msg = (
                f"命中 · cache_read={usage.get('cache_read')} / prompt={usage.get('total_prompt')}"
                if passed
                else (
                    f"未命中 · cache_read={usage.get('cache_read')} · {rd.get('error') or ''}"
                )
            )
        sample = None
        # 对齐 samples 顺序：round_i 对应 samples[round_i]
        samples = probe.get("samples") or []
        idx = int(rd.get("round") or 0)
        if 0 <= idx < len(samples):
            sample = samples[idx]
        case = {
            "case_id": cid,
            "check_id": None,
            "name": name,
            "severity": "recommend",
            "passed": passed,
            "sample": sample,
            "message": msg,
            "evidence": {
                "warmup": rd.get("warmup"),
                "hit": rd.get("hit"),
                "usage": usage,
            },
            "checklist_item": "Prefix Cache 命中率",
            "inputs": [],
            "suite": SUITE_CACHE,
        }
        cases.append(case)
        _log_case_done(
            case_id=cid,
            passed=passed,
            message=msg,
            sample=sample,
            severity="recommend",
        )

    summary_passed = (j.get("verdict") == "pass")
    summary_msg = j.get("summary") or ""
    rate = j.get("hit_rate")
    cov = j.get("coverage")
    if rate is not None:
        summary_msg = (
            f"{summary_msg} · hit_rate={rate * 100:.1f}%"
            + (f" · coverage={cov * 100:.1f}%" if cov is not None else "")
        )
    last_sample = (probe.get("samples") or [None])[-1]
    summary_case = {
        "case_id": "must.cache_hit_rate",
        "check_id": "cache_hit",
        "name": "缓存 · 请求级命中率",
        "severity": "must",
        "passed": summary_passed,
        "sample": last_sample,
        "message": summary_msg,
        "evidence": {
            "hit_rate": j.get("hit_rate"),
            "coverage": j.get("coverage"),
            "saved_tokens": j.get("saved_tokens"),
            "measured": j.get("measured"),
            "hit_count": j.get("hit_count"),
            "prompt_cache_key_dropped": probe.get("prompt_cache_key_dropped"),
        },
        "checklist_item": "Prefix Cache 命中率",
        "inputs": [],
        "suite": SUITE_CACHE,
    }
    cases.append(summary_case)
    _log_case_done(
        case_id="must.cache_hit_rate",
        passed=summary_passed,
        message=summary_msg,
        sample=last_sample,
        severity="must",
    )
    return cases, probe



# ---------------------------------------------------------------------------
# Cache + judgment
# ---------------------------------------------------------------------------


def run_model(
    model: str,
    out_dir: Path,
    *,
    dry_run: bool = False,
    smoke: bool = False,
    print_request: bool = False,
) -> dict[str, Any]:
    dump_dir = (out_dir / "dev-requests") if print_request else None
    run_id = str(uuid.uuid4())
    salt_tail = hashlib.md5(f"{model}-{run_id}".encode()).hexdigest()
    run_salt = f"{run_id}.{salt_tail}"
    user_id = f"kimik3-ping-{run_salt}"

    samples: list[dict[str, Any]] = []
    aborted_reason: str | None = None

    ping_body = {
        "model": model,
        "messages": [{"role": "user", "content": "Reply with exactly: ok"}],
        "max_tokens": 16,
        "stream": False,
        "user": user_id,
    }
    if dry_run:
        samples.append(_dry_sample(model, ping_body, cached=0, reasoning=None))
    else:
        ping = post_chat(
            ping_body,
            timeout=60,
            print_request=print_request,
            request_dump_dir=dump_dir,
            request_label=f"ping · {model}",
        )
        samples.append(ping)
        if not ping.get("ok"):
            aborted_reason = f"探活失败 status={ping.get('status')} error={ping.get('error')}"
            print(f"    ! abort: {aborted_reason}", flush=True)

    capabilities = run_capability_cases(
        model,
        dry_run=dry_run,
        smoke=smoke,
        print_request=print_request and not dry_run,
        dump_dir=dump_dir,
    )
    thinking_param = run_thinking_and_param_cases(
        model,
        dry_run=dry_run,
        print_request=print_request and not dry_run,
        dump_dir=dump_dir,
    )
    # Prefix Cache：前缀缓存探针（预热 + 测量）；smoke 用更小前缀/轮次
    cache_cases, cache_probe = run_cache_hit_cases(
        model,
        dry_run=dry_run,
        smoke=smoke,
        print_request=print_request and not dry_run,
        dump_dir=dump_dir,
    )
    capabilities = capabilities + thinking_param + cache_cases
    judgment = judge_model(model, samples, capabilities)
    judgment["thinking_param"] = _thinking_param_judgment(
        thinking_param, requested_model=model
    )
    cj = (cache_probe or {}).get("judgment") or {}
    judgment["cache"] = {
        "skipped": False,
        "verdict": cj.get("verdict"),
        "tone": cj.get("tone"),
        "summary": cj.get("summary"),
        "hit_rate": cj.get("hit_rate"),
        "coverage": cj.get("coverage"),
        "saved_tokens": cj.get("saved_tokens"),
        "cache_write_tokens": cj.get("cache_write_tokens"),
        "measured": cj.get("measured"),
        "hit_count": cj.get("hit_count"),
        "failed_rounds": cj.get("failed_rounds"),
        "field_missing": cj.get("field_missing"),
        "warmup_ms": cj.get("warmup_ms"),
        "hit_avg_ms": cj.get("hit_avg_ms"),
        "miss_avg_ms": cj.get("miss_avg_ms"),
        "prefix_tokens": cache_probe.get("prefix_tokens"),
        "measure_rounds": cache_probe.get("measure_rounds"),
        "prompt_cache_key_dropped": cache_probe.get("prompt_cache_key_dropped"),
        "rounds": cj.get("rounds") or [],
    }
    if aborted_reason:
        judgment["summary"] = f"[探活失败: {aborted_reason}] " + judgment["summary"]

    stamp = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H-%M-%S")
    export_path = out_dir / f"kimik3-run-{run_id[:8]}-{model}-{stamp}.txt"
    write_export(
        export_path,
        model,
        run_id,
        judgment,
        samples,
        capabilities,
    )
    inputs_path = out_dir / f"kimik3-inputs-{run_id[:8]}-{model}-{stamp}.txt"
    write_inputs_export(
        inputs_path,
        model,
        run_id,
        samples,
        capabilities,
    )

    return {
        "model": model,
        "provider": PROVIDER,
        "protocol": PROTOCOL,
        "supplier_name": get_supplier_name(),
        "base_url": get_base_url(),
        "run_id": run_id,
        "export_path": str(export_path),
        "inputs_path": str(inputs_path),
        "judgment": judgment,
        "capabilities": [
            {
                "case_id": c["case_id"],
                "name": c["name"],
                "severity": c["severity"],
                "passed": c["passed"],
                "message": c["message"],
                "checklist_item": c["checklist_item"],
                "suite": c.get("suite") or SUITE_FUNCTIONAL,
                "evidence": c.get("evidence"),
                "http_status": (c.get("sample") or {}).get("status"),
                "latency_ms": (c.get("sample") or {}).get("elapsed_ms"),
                "e2e_ms": (c.get("sample") or {}).get("elapsed_ms"),
                "ttft_ms": sample_ttft_ms(c.get("sample")),
                "ttfb_ms": sample_ttfb_ms(c.get("sample")),
                "error": (c.get("sample") or {}).get("error"),
                "request_body": _redact(((c.get("sample") or {}).get("request") or {}).get("body")),
                "response_body": _preview_json(
                    (((c.get("sample") or {}).get("response") or {}).get("body")),
                ),
            }
            for c in capabilities
        ],
        "errors": [s.get("error") for s in samples if s.get("error")],
        "http_ok": sum(1 for s in samples if s.get("ok")),
        "http_total": len(samples),
        "aborted_reason": aborted_reason,
        "cache_rounds_planned": int(cache_probe.get("measure_rounds") or 0) + 1,
        "cache_requests_per_round": 1,
        "cache_rounds_executed": len((cache_probe.get("judgment") or {}).get("rounds") or []),
    }



def judge_model(
    model: str,
    samples: list[dict[str, Any]],
    capabilities: list[dict[str, Any]],
) -> dict[str, Any]:
    checks: list[dict[str, Any]] = []

    http_ok = all(s.get("ok") for s in samples) if samples else False
    checks.append(
        {
            "id": "http_ok",
            "name": "请求成功",
            "passed": http_ok,
            "weight": CHECK_WEIGHTS["http_ok"],
            "detail": f"{sum(1 for s in samples if s.get('ok'))}/{len(samples)} HTTP 成功",
        }
    )

    ping = samples[0] if samples else None
    ping_ok = bool(ping and ping.get("ok"))
    checks.append(
        {
            "id": "ping_ok",
            "name": "探活",
            "passed": ping_ok,
            "weight": CHECK_WEIGHTS["ping_ok"],
            "detail": "探活成功" if ping_ok else f"探活失败: {(ping or {}).get('error')}",
        }
    )

    model_ok = False
    usage_ok = False
    creates: list[int] = []
    reads: list[int] = []
    for s in samples:
        body = ((s.get("response") or {}).get("body")) if s.get("response") else None
        usage = extract_usage(body if isinstance(body, dict) else None)
        if isinstance(body, dict) and body.get("model"):
            # 允许网关改写前缀，至少包含 kimi / 声称名片段
            echoed = str(body.get("model"))
            if model in echoed or "kimi" in echoed.lower():
                model_ok = True
        if usage.get("prompt_tokens") or usage.get("completion_tokens"):
            usage_ok = True

    checks.append(
        {
            "id": "model_match",
            "name": "模型回显",
            "passed": model_ok or bool(samples and samples[0].get("ok")),
            "weight": CHECK_WEIGHTS["model_match"],
            "detail": "响应含模型标识" if model_ok else "未明确回显模型名（若 HTTP 成功仍给部分认可）",
        }
    )
    # model_match: if HTTP ok but no echo, still pass lightly when ping ok
    if not model_ok and ping_ok:
        checks[-1]["passed"] = True
        checks[-1]["detail"] = "HTTP 成功但未回显 model（网关可能剥离），按探活通过处理"

    checks.append(
        {
            "id": "usage_present",
            "name": "usage 回传",
            "passed": usage_ok,
            "weight": CHECK_WEIGHTS["usage_present"],
            "detail": "usage 存在" if usage_ok else "缺少 usage",
        }
    )
    # 协议必过：Usage 非流式专测（若已执行）并入 usage_present
    usage_ns_cap = next(
        (c for c in capabilities if c.get("case_id") == "must.usage_non_stream"),
        None,
    )
    if usage_ns_cap is not None:
        checks[-1]["passed"] = bool(usage_ok and usage_ns_cap.get("passed"))
        if not usage_ns_cap.get("passed"):
            checks[-1]["detail"] = usage_ns_cap.get("message") or "Usage 非流式未通过"
        elif usage_ok:
            checks[-1]["detail"] = "usage 存在（含非流式专测）"

    # Prefix Cache 命中率
    cache_cap = next(
        (c for c in capabilities if c.get("case_id") == "must.cache_hit_rate"),
        None,
    )
    if cache_cap is not None:
        checks.append(
            {
                "id": "cache_hit",
                "name": "Prefix Cache 命中率",
                "passed": bool(cache_cap.get("passed")),
                "weight": CHECK_WEIGHTS["cache_hit"],
                "detail": cache_cap.get("message") or "未执行",
                "gate": True,
            }
        )

    cap_by_check = {c["check_id"]: c for c in capabilities if c.get("check_id")}
    for cid, name in (
        ("stream_integrity", "Stream 完整性"),
        ("usage_stream", "Usage 流式"),
        ("image_base64", "Image_base64"),
        ("video_base64", "Video_base64"),
        ("tool_choice", "tool_choice 分支"),
        ("structured_output", "结构化输出"),
        ("reasoning_effort", "reasoning_effort"),
        ("thinking_switch", "K3 思考始终开启"),
    ):
        cap = cap_by_check.get(cid)
        checks.append(
            {
                "id": cid,
                "name": name,
                "passed": bool(cap and cap.get("passed")),
                "weight": CHECK_WEIGHTS[cid],
                "detail": (cap or {}).get("message") or "未执行",
                "gate": True,
            }
        )

    score = sum(c["weight"] for c in checks if c["passed"])
    passed_n = sum(1 for c in checks if c["passed"])
    total = len(checks)
    gate_fail = [c["id"] for c in checks if c["id"] in GATE_CHECKS and not c["passed"]]
    must_fail = [
        str(c.get("case_id"))
        for c in capabilities
        if c.get("severity") == "must"
        and not c.get("passed")
        and c.get("case_id") not in WAIVED_CASE_IDS
        and (c.get("suite") or SUITE_FUNCTIONAL) == SUITE_FUNCTIONAL
        and not str(c.get("case_id") or "").startswith("optional.")
    ]

    if gate_fail or must_fail:
        verdict = "fail"
    elif score >= 85 and passed_n == total:
        verdict = "pass"
    elif score >= 60:
        verdict = "suspicious"
    else:
        verdict = "fail"

    conf = 0.95 if verdict == "pass" else (0.7 if verdict == "suspicious" else 0.45)
    rec = [c for c in capabilities if c["severity"] == "recommend"]
    summary = (
        f"{passed_n}/{total} 项通过 · score {score}/100 · "
        f"建议项 {sum(1 for c in rec if c['passed'])}/{len(rec)}"
    )
    if gate_fail:
        summary += f" · 门禁失败 {len(gate_fail)} 项"
    if must_fail:
        summary += f" · must 失败 {len(must_fail)} 项"

    # 探活样本并入延迟汇总（与能力用例同一口径）
    latency_rows = list(capabilities)
    for i, s in enumerate(samples):
        latency_rows.append(
            {
                "case_id": f"ping/{i + 1}",
                "sample": s,
                "e2e_ms": s.get("elapsed_ms"),
                "latency_ms": s.get("elapsed_ms"),
                "ttft_ms": sample_ttft_ms(s),
                "ttfb_ms": sample_ttfb_ms(s),
            }
        )
    latency = summarize_latency(latency_rows)
    return {
        "detect_id": "kimi_k3_admission",
        "detect_name": "Kimi-K3 接入检测（能力项）",
        "verdict": verdict,
        "score": score,
        "confidence": conf,
        "passed": passed_n,
        "total": total,
        "summary": summary,
        "checks": checks,
        "gate_failures": gate_fail,
        "must_failures": must_fail,
        "creates": creates,
        "reads": reads,
        "latencies_ms": [s.get("elapsed_ms") for s in samples],
        "latency": latency,
    }



def write_export(
    path: Path,
    model: str,
    run_id: str,
    judgment: dict[str, Any],
    samples: list[dict[str, Any]],
    capabilities: list[dict[str, Any]],
) -> None:
    now = datetime.now().strftime("%Y/%m/%d, %I:%M:%S %p")
    lines = [
        "=== Kimi-K3 完整检测原始报文导出 ===",
        f"Run ID: {run_id}",
        f"声称模型: {model}",
        f"Provider: {PROVIDER}",
        f"协议: {PROTOCOL}",
        f"Base URL: {get_base_url()}",
        f"导出时间: {now}",
        f"结论: {judgment['verdict']} · score {judgment['score']}/100 · conf {judgment['confidence']:.2f}",
        f"摘要: {judgment['summary']}",
        f"缓存/探活请求数: {len(samples)}",
        f"能力用例数: {len(capabilities)}",
        "",
    ]
    for i, s in enumerate(samples, start=1):
        lines += [
            "---",
            f"### 请求 {i} / {len(samples)}",
            (
                f"HTTP {s.get('status')} | E2E {s.get('elapsed_ms')} ms"
                f" | TTFB {fmt_ms(sample_ttfb_ms(s))} ms"
                f" | TTFT {fmt_ms(sample_ttft_ms(s))} ms"
            ),
            "",
            "--- REQUEST ---",
            f"POST {s['request']['url']}",
            "Headers:",
            "  Content-Type: application/json",
            "  Authorization: Bearer [REDACTED]",
            "Body:",
            json.dumps(_redact(s["request"]["body"]), ensure_ascii=False, indent=2),
            "",
            "--- RESPONSE ---",
        ]
        if s.get("response"):
            lines.append(f"Status: {s.get('status')}")
            body = s["response"].get("body")
            if isinstance(body, dict):
                lines.append(json.dumps(body, ensure_ascii=False, indent=2))
            else:
                lines.append(str(s["response"].get("raw") or body))
        else:
            lines.append(f"ERROR: {s.get('error')}")
        lines.append("")

    lines += ["", "========================================"]
    for suite, title in (
        (SUITE_FUNCTIONAL, "功能用例"),
        (SUITE_THINKING_PARAM, "思考生效 + 参数约束"),
    ):
        subset = _cases_by_suite(capabilities, suite)
        if not subset:
            continue
        lines += ["", f"=== {title} ===", ""]
        for c in subset:
            s = c.get("sample") or {}
            lines += [
                "---",
                f"### {c['case_id']} · {c['name']} · {_cap_result_flag(c)}",
                f"检查项: {c.get('checklist_item')}",
                f"说明: {c.get('message')}",
                (
                f"HTTP {s.get('status')} | E2E {s.get('elapsed_ms')} ms"
                f" | TTFB {fmt_ms(sample_ttfb_ms(s))} ms"
                f" | TTFT {fmt_ms(sample_ttft_ms(s))} ms"
            ),
                "Evidence:",
                json.dumps(c.get("evidence") or {}, ensure_ascii=False, indent=2),
                "",
            ]
            if s.get("request"):
                lines.append("Body:")
                lines.append(json.dumps(_redact(s["request"].get("body")), ensure_ascii=False, indent=2))
                lines.append("")
            if s.get("response") and isinstance(s["response"].get("body"), dict):
                lines.append("Response:")
                lines.append(json.dumps(s["response"]["body"], ensure_ascii=False, indent=2)[:4000])
                lines.append("")

    path.write_text("\n".join(lines), encoding="utf-8")


def write_inputs_export(
    path: Path,
    model: str,
    run_id: str,
    samples: list[dict[str, Any]],
    capabilities: list[dict[str, Any]],
) -> None:
    """仅导出发给模型的请求输入，便于单独阅读（不含响应）。"""
    now = datetime.now().strftime("%Y/%m/%d, %I:%M:%S %p")
    entries: list[tuple[str, dict[str, Any] | None]] = []

    for i, s in enumerate(samples, start=1):
        label = "探活" if i == 1 else f"样本 {i}"
        body = ((s.get("request") or {}).get("body")) if s.get("request") else None
        entries.append((f"{label} · 请求 {i}/{len(samples)}", body))

    for c in capabilities:
        case_label = f"{c.get('case_id')} · {c.get('name')}"
        inputs = c.get("inputs") or []
        if inputs:
            for item in inputs:
                sub = item.get("label") or "input"
                entries.append((f"{case_label} · {sub}", item.get("body")))
        else:
            body = (((c.get("sample") or {}).get("request") or {}).get("body"))
            entries.append((case_label, body))

    lines = [
        "=== Kimi-K3 测试模型输入（仅 REQUEST Body）===",
        f"Run ID: {run_id}",
        f"声称模型: {model}",
        f"Provider: {PROVIDER}",
        f"协议: {PROTOCOL}",
        f"Base URL: {get_base_url()}",
        f"Endpoint: {chat_url()}",
        f"导出时间: {now}",
        f"输入条目数: {len(entries)}",
        "说明: 长字段（如 base64）已截断脱敏，完整报文见同次 run 的 kimik3-run-*.txt",
        "",
    ]
    for idx, (label, body) in enumerate(entries, start=1):
        lines += [
            "----------------------------------------",
            f"### 输入 {idx} / {len(entries)} · {label}",
            "",
        ]
        if body is None:
            lines.append("(无请求体)")
        else:
            lines.append(json.dumps(_redact(body), ensure_ascii=False, indent=2))
        lines.append("")

    path.write_text("\n".join(lines), encoding="utf-8")


def _rollup_superseded(case_id: str, failed_ids: frozenset[str]) -> bool:
    """汇总用例是否已被更具体的失败子项覆盖。"""
    if case_id not in ROLLUP_CASE_IDS:
        return False
    if case_id == "must.tool_choice":
        return any(x.startswith("must.tool_choice_") for x in failed_ids)
    if case_id == "must.thinking_switch":
        return any(
            x.startswith("must.thinking_") and x != "must.thinking_switch"
            for x in failed_ids
        )
    if case_id == "must.structured_output":
        return any(x in ("must.json_object", "must.json_schema") for x in failed_ids)
    return False


def _collect_failed_cases(r: dict[str, Any]) -> list[dict[str, str]]:
    """汇总失败项（去重：优先叶子用例；同源门禁/汇总行不重复列出）。"""
    capabilities = r.get("capabilities") or []
    failed_caps = [c for c in capabilities if _cap_result_flag(c) == "FAIL"]
    failed_ids = frozenset(str(c.get("case_id") or "") for c in failed_caps)
    covered_gate_ids = {
        str(c.get("check_id")) for c in failed_caps if c.get("check_id")
    }

    rows: list[dict[str, str]] = []
    for c in failed_caps:
        case_id = str(c.get("case_id") or "")
        if _rollup_superseded(case_id, failed_ids):
            continue
        suite = str(c.get("suite") or SUITE_FUNCTIONAL)
        kind = "思考/参数" if suite == SUITE_THINKING_PARAM else "功能"
        rows.append(
            {
                "kind": kind,
                "case_id": case_id,
                "severity": str(c.get("severity") or ""),
                "name": str(c.get("name") or ""),
                "message": str(c.get("message") or ""),
            }
        )

    for c in (r.get("judgment") or {}).get("checks") or []:
        if c.get("passed"):
            continue
        gate_id = str(c.get("id") or "")
        if gate_id in covered_gate_ids:
            continue
        rows.append(
            {
                "kind": "评分子项",
                "case_id": gate_id,
                "severity": "gate" if c.get("gate") else "check",
                "name": str(c.get("name") or ""),
                "message": str(c.get("detail") or ""),
            }
        )
    return rows


def _failed_cases_column_html(failed: list[dict[str, str]], *, anchor: str) -> str:
    if not failed:
        return "<span class='ok'>无</span>"
    items = []
    for item in failed:
        label = item["case_id"] or item["name"] or "?"
        items.append(
            f"<li><a href='#{html.escape(anchor)}'><code>{html.escape(label)}</code></a>"
            f"<span class='meta'> · {html.escape(item['kind'])}</span></li>"
        )
    return (
        f"<div class='fail-col'><div class='err'>{len(failed)} 项失败</div>"
        f"<ul>{''.join(items)}</ul></div>"
    )


def _failed_cases_summary_section(results: list[dict[str, Any]]) -> str:
    """报告顶部：全部错误用例汇总到一张表。"""
    body_rows: list[str] = []
    total = 0
    for r in results:
        model = str(r.get("model") or "")
        failed = _collect_failed_cases(r)
        total += len(failed)
        anchor = f"failures-{html.escape(model)}"
        for item in failed:
            body_rows.append(
                "<tr>"
                f"<td><code>{html.escape(model)}</code></td>"
                f"<td>{html.escape(item['kind'])}</td>"
                f"<td>{html.escape(item['severity'])}</td>"
                f"<td><a href='#{anchor}'><code>{html.escape(item['case_id'])}</code></a></td>"
                f"<td>{html.escape(item['name'])}</td>"
                f"<td class='err'>{html.escape(item['message'])}</td>"
                "</tr>"
            )
    if not body_rows:
        return """
<section class="card">
  <h2 class="ok">错误用例汇总</h2>
  <p class="ok">无失败用例。</p>
</section>
"""
    return f"""
<section class="card" id="fail-summary">
  <h2 class="bad">错误用例汇总（{total}）</h2>
  <p class="meta">仅列出未通过项；点击 Case 可跳到失败详情。</p>
  <table>
    <thead><tr><th>模型</th><th>套件</th><th>级别</th><th>Case</th><th>名称</th><th>原因</th></tr></thead>
    <tbody>{''.join(body_rows)}</tbody>
  </table>
</section>
"""


def _html_json_block(value: Any, *, limit: int = 4000) -> str:
    text = json.dumps(value, ensure_ascii=False, indent=2, default=str)
    if len(text) > limit:
        text = text[:limit] + f"\n…<truncated {len(text) - limit} chars>"
    return f'<pre class="io">{html.escape(text)}</pre>'


def _failure_detail_cards(r: dict[str, Any]) -> str:
    """把失败检查项 / 能力用例的原因、证据、请求与响应嵌进 HTML。"""
    cards: list[str] = []
    failed_checks = [c for c in (r.get("judgment") or {}).get("checks") or [] if not c.get("passed")]
    failed_caps = [
        c for c in (r.get("capabilities") or []) if _cap_result_flag(c) == "FAIL"
    ]
    if not failed_checks and not failed_caps:
        return ""

    check_blocks = []
    for c in failed_checks:
        check_blocks.append(
            "<li>"
            f"<code>{html.escape(c.get('id') or '')}</code> · {html.escape(c.get('name') or '')}"
            f"<div class='err'>{html.escape(str(c.get('detail') or ''))}</div>"
            "</li>"
        )

    cap_blocks = []
    for c in failed_caps:
        parts = [
            f"<h5><code>{html.escape(c.get('case_id') or '')}</code> · "
            f"{html.escape(c.get('name') or '')}</h5>",
            f"<p><b>结果</b>：{_cap_result_flag(c)} · HTTP {html.escape(str(c.get('http_status')))} · "
            f"E2E {html.escape(fmt_ms(c.get('e2e_ms') or c.get('latency_ms')))} ms · "
            f"TTFB {html.escape(fmt_ms(c.get('ttfb_ms')))} ms · "
            f"TTFT {html.escape(fmt_ms(c.get('ttft_ms')))} ms</p>",
            f"<p><b>原因</b>：<span class='err'>{html.escape(str(c.get('message') or ''))}</span></p>",
        ]
        if c.get("error"):
            parts.append(
                f"<p><b>错误</b>：<span class='err'>{html.escape(str(c.get('error')))}</span></p>"
            )
        if c.get("checklist_item"):
            parts.append(f"<p><b>检查项</b>：{html.escape(str(c.get('checklist_item')))}</p>")
        if c.get("evidence") is not None:
            parts.append("<p><b>证据 evidence</b></p>")
            parts.append(_html_json_block(c.get("evidence"), limit=3000))
        if c.get("request_body") is not None:
            parts.append("<p><b>请求输入 request</b></p>")
            parts.append(_html_json_block(c.get("request_body"), limit=3500))
        if c.get("response_body") is not None:
            parts.append("<p><b>响应输出 response</b></p>")
            parts.append(_html_json_block(c.get("response_body"), limit=3500))
        cap_blocks.append("<div class='fail-case'>" + "".join(parts) + "</div>")

    return f"""
  <h4 id="failures">失败详情（原因 / 证据 / 输入输出）</h4>
  <div class="fail-box">
    <h5>失败评分子项</h5>
    <ul>{''.join(check_blocks) if check_blocks else '<li>无</li>'}</ul>
    <h5>失败能力用例</h5>
    {''.join(cap_blocks) if cap_blocks else '<p>无</p>'}
  </div>
"""


def _html_cache_hit_section(cache: dict[str, Any] | None, *, model: str) -> str:
    """前缀缓存探针 报告：汇总卡 + 分轮表 + Token 构成堆叠条。"""
    if not cache or cache.get("skipped"):
        return (
            "<h4>缓存命中率</h4>"
            "<p class='meta'>未执行 Prefix Cache 探针</p>"
        )

    def pct(v: Any) -> str:
        if v is None:
            return "—"
        try:
            return f"{float(v) * 100:.1f}%"
        except (TypeError, ValueError):
            return "—"

    def num(v: Any) -> str:
        if v is None:
            return "—"
        return str(v)

    tone = cache.get("tone") or (
        "ok"
        if cache.get("verdict") == "pass"
        else ("warn" if cache.get("hit_rate") else "err")
    )
    badge_style = {
        "ok": "background:#e8f6ee;color:#067d3c",
        "warn": "background:#fff4e5;color:#b54708",
        "err": "background:#fdeceb;color:#b42318",
    }.get(str(tone), "background:#eee;color:#555")
    rate_color = {
        "ok": "#067d3c",
        "warn": "#b54708",
        "err": "#b42318",
    }.get(str(tone), "#1b1b1b")

    hit_rate = cache.get("hit_rate")
    coverage = cache.get("coverage")
    measured = int(cache.get("measured") or 0)
    hit_count = int(cache.get("hit_count") or 0)
    failed = int(cache.get("failed_rounds") or 0)
    saved = cache.get("saved_tokens")
    write_tok = cache.get("cache_write_tokens")
    hit_avg = cache.get("hit_avg_ms")
    warmup_ms = cache.get("warmup_ms")
    lat_sub = ""
    if warmup_ms is not None and hit_avg is not None:
        lat_sub = f"预热 {warmup_ms} → 命中 {hit_avg} ms"
    fail_sub = f" · 失败 {failed}" if failed else ""
    dropped = (
        "<span class='cache-pill' style='background:#fff4e5;color:#b54708'>"
        "已去掉 prompt_cache_key</span>"
        if cache.get("prompt_cache_key_dropped")
        else ""
    )

    rounds = cache.get("rounds") or []
    # 若 summary.json 里没有 rounds，尝试从 capability evidence 拼
    if not rounds:
        return (
            "<h4>缓存命中率 · 长文固定 + 随机数变化</h4>"
            f"<p class='meta'>同一段长文 · 每条「简洁一点，随机数=…」不同"
            f" · 前缀≈{html.escape(str(cache.get('prefix_tokens') or '—'))} token"
            f" · 预热1 + 测量 {html.escape(str(cache.get('measure_rounds') or '—'))}"
            f" {dropped}</p>"
            f"<p><span class='cache-pill' style='{badge_style}'>"
            f"{html.escape(str(cache.get('summary') or cache.get('verdict') or ''))}"
            f"</span></p>"
            f"<p class='meta'>hit_rate={pct(hit_rate)} · coverage={pct(coverage)} · "
            f"saved={num(saved)}</p>"
        )

    row_html = []
    chart_cols = []
    max_prompt = 1
    for rd in rounds:
        usage = rd.get("usage") or {}
        total_p = usage.get("total_prompt")
        cache_r = usage.get("cache_read")
        cache_w = usage.get("cache_write")
        try:
            total_i = int(total_p) if total_p is not None else 0
        except (TypeError, ValueError):
            total_i = 0
        try:
            read_i = int(cache_r) if cache_r is not None else 0
        except (TypeError, ValueError):
            read_i = 0
        try:
            write_i = int(cache_w) if cache_w is not None else 0
        except (TypeError, ValueError):
            write_i = 0
        uncached = max(0, total_i - read_i - write_i) if total_p is not None else None
        max_prompt = max(max_prompt, total_i, 1)

        if rd.get("status") == "error":
            badge, bstyle = "失败", "background:#fdeceb;color:#b42318"
        elif rd.get("warmup"):
            if rd.get("hit"):
                badge, bstyle = "预热已命中", "background:#e8f6ee;color:#067d3c"
            else:
                badge, bstyle = "预热", "background:#f0f0f0;color:#6b7280"
        elif rd.get("hit"):
            badge, bstyle = "命中", "background:#e8f6ee;color:#067d3c"
        else:
            badge, bstyle = "未命中", "background:#fff4e5;color:#b54708"

        label = "预热" if rd.get("warmup") else f"#{rd.get('round')}"
        row_html.append(
            "<tr>"
            f"<td class='mono'>{html.escape(label)}</td>"
            f"<td><span class='cache-pill' style='{bstyle}'>{badge}</span></td>"
            f"<td class='mono' style='text-align:right'>"
            f"{rd.get('http_status') if rd.get('http_status') is not None else 'ERR'}</td>"
            f"<td class='mono' style='text-align:right'>{num(total_p)}</td>"
            f"<td class='mono' style='text-align:right;"
            f"color:{'#067d3c' if read_i else '#9ca3af'}'>{num(cache_r)}</td>"
            f"<td class='mono' style='text-align:right;"
            f"color:{'#b54708' if write_i else '#9ca3af'}'>{num(cache_w)}</td>"
            f"<td class='mono' style='text-align:right'>{num(uncached)}</td>"
            f"<td class='mono' style='text-align:right'>{num(usage.get('output'))}</td>"
            f"<td class='mono' style='text-align:right'>"
            f"{(str(rd.get('duration_ms')) + ' ms') if rd.get('duration_ms') is not None else '—'}</td>"
            "</tr>"
        )

        # 堆叠比例（相对本轮 total；无 total 时用读写和）
        base = total_i if total_i > 0 else max(read_i + write_i + (uncached or 0), 1)
        pct_read = 100.0 * read_i / base
        pct_write = 100.0 * write_i / base
        pct_uncached = max(0.0, 100.0 - pct_read - pct_write)
        chart_cols.append(
            "<div class='cache-bar-col'>"
            f"<div class='cache-bar' title='读{read_i} / 写{write_i} / 未缓存{uncached}'>"
            f"<div class='seg read' style='height:{pct_read:.2f}%'></div>"
            f"<div class='seg write' style='height:{pct_write:.2f}%'></div>"
            f"<div class='seg uncached' style='height:{pct_uncached:.2f}%'></div>"
            "</div>"
            f"<div class='cache-bar-label'>{html.escape(label)}</div>"
            "</div>"
        )

    return f"""
  <h4>缓存命中率 · 长文固定 + 随机数变化</h4>
  <p class="meta">同一段长文 · 每条「简洁一点，随机数=…」不同（流式 user.content 两段 text）
     · 模型 <code>{html.escape(model)}</code>
     · 前缀≈{html.escape(str(cache.get('prefix_tokens') or '—'))} token
     · 预热 1 + 测量 {html.escape(str(cache.get('measure_rounds') or measured))}
     {dropped}</p>
  <div class="cache-head">
    <span class="cache-title">OpenAI Chat Completions</span>
    <span class="cache-pill" style="{badge_style}">{html.escape(str(cache.get('summary') or ''))}</span>
  </div>
  <div class="cache-stats">
    <div class="cache-stat">
      <div class="l">请求级命中率</div>
      <div class="v" style="color:{rate_color}">{pct(hit_rate)}</div>
      <div class="s">{hit_count}/{measured} 轮{fail_sub}</div>
    </div>
    <div class="cache-stat">
      <div class="l">Token 覆盖率</div>
      <div class="v">{pct(coverage)}</div>
    </div>
    <div class="cache-stat">
      <div class="l">节省 Token</div>
      <div class="v">{num(saved)}</div>
    </div>
    <div class="cache-stat">
      <div class="l">缓存写入</div>
      <div class="v">{num(write_tok) if write_tok else '—'}</div>
    </div>
    <div class="cache-stat">
      <div class="l">命中均延迟</div>
      <div class="v">{(str(hit_avg) + ' ms') if hit_avg is not None else '—'}</div>
      <div class="s">{html.escape(lat_sub)}</div>
    </div>
  </div>
  <table class="cache-rounds">
    <thead><tr>
      <th>轮次</th><th>判定</th><th style="text-align:right">HTTP</th>
      <th style="text-align:right">总输入</th><th style="text-align:right">缓存读</th>
      <th style="text-align:right">缓存写</th><th style="text-align:right">未缓存</th>
      <th style="text-align:right">输出</th><th style="text-align:right">耗时</th>
    </tr></thead>
    <tbody>{''.join(row_html)}</tbody>
  </table>
  <div class="cache-chart-wrap">
    <div class="cache-chart-title">每轮输入 Token 构成</div>
    <div class="cache-legend">
      <span><i class="lg read"></i>缓存读取</span>
      <span><i class="lg write"></i>缓存写入</span>
      <span><i class="lg uncached"></i>未缓存输入</span>
    </div>
    <div class="cache-chart">{''.join(chart_cols)}</div>
    <p class="meta" style="margin-top:10px">理想形态：预热轮主要为「缓存写入 / 未缓存输入」，
      后续轮次绝大部分为「缓存读取」。</p>
  </div>
"""


def render_html_report(results: list[dict[str, Any]], out_path: Path) -> None:
    rows = []
    for r in results:
        j = r["judgment"]
        color = {"pass": "#067d3c", "suspicious": "#b54708", "fail": "#b42318"}.get(
            j["verdict"], "#555"
        )
        lat = j.get("latency") or {}
        failed = _collect_failed_cases(r)
        fail_anchor = f"failures-{r['model']}"
        rows.append(
            "<tr>"
            f"<td><code>{html.escape(r['model'])}</code></td>"
            f"<td style='color:{color};font-weight:700'>{html.escape(j['verdict'])}</td>"
            f"<td>{j['score']}/100</td>"
            f"<td>{j['passed']}/{j['total']}</td>"
            f"<td>{html.escape(fmt_ms(((lat.get('ttft_ms') or {}).get('p50'))))}</td>"
            f"<td>{html.escape(fmt_ms(((lat.get('e2e_ms') or {}).get('p50'))))}</td>"
            f"<td>{html.escape(j['summary'])}</td>"
            f"<td>{_failed_cases_column_html(failed, anchor=fail_anchor)}</td>"
            f"<td><code>{html.escape(Path(r['export_path']).name)}</code></td>"
            "</tr>"
        )

    cap_sections = []
    for r in results:
        def _cap_table(suite: str) -> str:
            rows = []
            for c in _cases_by_suite(r.get("capabilities") or [], suite):
                flag = _cap_result_flag(c)
                color = {"PASS": "#067d3c", "SKIP": "#6b7280", "FAIL": "#b42318"}.get(flag, "#555")
                rows.append(
                    "<tr>"
                    f"<td><code>{html.escape(c['case_id'])}</code></td>"
                    f"<td>{html.escape(c['severity'])}</td>"
                    f"<td>{html.escape(c['name'])}</td>"
                    f"<td style='color:{color};font-weight:700'>{flag}</td>"
                    f"<td>{c.get('http_status')}</td>"
                    f"<td>{html.escape(fmt_ms(c.get('e2e_ms') or c.get('latency_ms')))}</td>"
                    f"<td>{html.escape(fmt_ms(c.get('ttfb_ms')))}</td>"
                    f"<td>{html.escape(fmt_ms(c.get('ttft_ms')))}</td>"
                    f"<td>{html.escape(c.get('message') or '')}</td>"
                    f"<td>{html.escape(c.get('checklist_item') or '')}</td>"
                    "</tr>"
                )
            if not rows:
                return "<p>无</p>"
            return (
                "<table><thead><tr><th>Case</th><th>级别</th><th>名称</th>"
                "<th>结果</th><th>HTTP</th><th>E2E ms</th><th>TTFB ms</th><th>TTFT ms</th>"
                "<th>说明</th><th>检查项</th></tr></thead>"
                f"<tbody>{''.join(rows)}</tbody></table>"
            )

        check_rows = []
        for c in r["judgment"].get("checks") or []:
            color = "#067d3c" if c["passed"] else "#b42318"
            check_rows.append(
                "<tr>"
                f"<td><code>{html.escape(c['id'])}</code></td>"
                f"<td>{html.escape(c['name'])}</td>"
                f"<td style='color:{color}'>{'PASS' if c['passed'] else 'FAIL'}</td>"
                f"<td>{c['weight']}</td>"
                f"<td>{html.escape(str(c.get('detail') or ''))}</td>"
                "</tr>"
            )
        fail_details = _failure_detail_cards(r)
        # Bind model-scoped anchor for overview / summary jumps
        fail_details = fail_details.replace(
            'id="failures"',
            f'id="failures-{html.escape(r["model"])}"',
            1,
        )
        latency_section = html_latency_section((r.get('judgment') or {}).get('latency'))
        tp = (r.get("judgment") or {}).get("thinking_param") or {}
        tp_line = (
            f"{html.escape(str(tp.get('verdict') or ''))} · {html.escape(str(tp.get('summary') or ''))}"
            if tp
            else ""
        )
        rm = tp.get("response_models") or {}
        rm_rows = []
        for item in rm.get("by_model") or []:
            cids = ", ".join(item.get("case_ids") or [])
            rm_rows.append(
                "<tr>"
                f"<td><code>{html.escape(str(item.get('model') or ''))}</code></td>"
                f"<td>{item.get('count')}</td>"
                f"<td style='font-size:12px'>{html.escape(cids)}</td>"
                "</tr>"
            )
        if not rm_rows:
            rm_rows.append("<tr><td colspan='3'>无响应 model 字段</td></tr>")
        status = rm.get("consistency_status") or (
            "fail" if rm.get("inconsistent") else ("pass" if rm.get("consistent") else "unknown")
        )
        if status == "pass":
            rm_banner = (
                f"<p class='ok'><b>模型一致性</b>：通过 · "
                f"{html.escape(str(rm.get('consistency_message') or '仅一种响应 model'))}</p>"
            )
        elif status == "fail":
            rm_banner = (
                f"<p class='warn'><b>模型一致性</b>：未通过 · "
                f"{html.escape(str(rm.get('consistency_message') or rm.get('warning') or ''))}</p>"
            )
        else:
            rm_banner = (
                f"<p class='meta'><b>模型一致性</b>：无法判定 · "
                f"{html.escape(str(rm.get('consistency_message') or '无响应 model'))}</p>"
            )
        rm_section = f"""
  <h4>返回模型汇总（思考/参数套件）</h4>
  <p class="meta">请求模型：<code>{html.escape(str(rm.get('requested_model') or r.get('model') or ''))}</code>
     · 响应去重数：{rm.get('unique_count', 0)}</p>
  {rm_banner}
  <table><thead><tr><th>响应 model</th><th>次数</th><th>用例 ID</th></tr></thead>
  <tbody>{''.join(rm_rows)}</tbody></table>
"""
        cap_sections.append(
            f"""
<section class="card">
  <h3>{html.escape(r['model'])} · 功能 {html.escape(r['judgment']['verdict'])} · {r['judgment']['score']}/100
      · 思考/参数 {html.escape(str(tp.get('verdict') or ''))}</h3>
  <p class="meta">Base {html.escape(r.get('base_url') or '')} ·
     export <code>{html.escape(Path(r['export_path']).name)}</code>
     {('<br/>思考生效 + 参数约束: ' + tp_line) if tp_line else ''}</p>
  <h4>评分子项</h4>
  <table><thead><tr><th>ID</th><th>名称</th><th>结果</th><th>权重</th><th>说明</th></tr></thead>
  <tbody>{''.join(check_rows)}</tbody></table>
  <h4>功能</h4>
  {_cap_table(SUITE_FUNCTIONAL)}
  <h4>思考生效 + 参数约束</h4>
  {_cap_table(SUITE_THINKING_PARAM)}
  {_html_cache_hit_section((r.get('judgment') or {}).get('cache'), model=str(r.get('model') or ''))}
  {rm_section}
  {latency_section}
  {fail_details}
</section>
"""
        )

    all_pass = all(r["judgment"]["verdict"] == "pass" for r in results) if results else False
    generated_at = datetime.now()
    footer = html_report_footer(
        purpose=purpose_for("Kimi-K3"),
        run_id=collect_run_id(results),
        generated_at=generated_at,
    )
    doc = f"""<!doctype html>
<html lang="zh-CN"><head><meta charset="utf-8"/>
<title>Kimi-K3 模型接入功能测试报告</title>
<style>
body{{font-family:ui-sans-serif,system-ui,sans-serif;margin:24px;background:#f7f5f2;color:#1b1b1b}}
h1{{margin:0 0 8px}}.meta{{color:#555;line-height:1.6}}
.card{{background:#fff;border:1px solid #e6e1da;border-radius:12px;padding:16px;margin:12px 0}}
table{{width:100%;border-collapse:collapse;font-size:14px}}
th,td{{border-bottom:1px solid #eee;padding:8px;text-align:left;vertical-align:top}}
th{{background:#faf8f5}}.ok{{color:#067d3c}}.bad{{color:#b42318}}.err{{color:#b42318}}
code{{font-size:12px}}
.fail-box{{background:#fff8f7;border:1px solid #f0d0cb;border-radius:10px;padding:12px;margin:12px 0}}
.fail-case{{border-top:1px solid #f0d0cb;padding-top:10px;margin-top:10px}}
.fail-col ul{{margin:6px 0 0;padding-left:18px;max-height:220px;overflow:auto}}
.fail-col li{{margin:2px 0;font-size:12px;line-height:1.4}}
.fail-col a{{color:#b42318;text-decoration:none}}
.fail-col a:hover{{text-decoration:underline}}
.warn{{background:#fff8e8;border:1px solid #f0d9a8;border-radius:8px;padding:10px 12px;color:#8a5a00;line-height:1.5}}
pre.io{{background:#1b1b1b;color:#f5f5f5;padding:12px;border-radius:8px;overflow:auto;font-size:12px;line-height:1.45;max-height:420px}}
.cache-head{{display:flex;align-items:center;gap:10px;flex-wrap:wrap;margin:8px 0 14px}}
.cache-title{{font-size:16px;font-weight:650}}
.cache-pill{{display:inline-flex;align-items:center;padding:3px 10px;border-radius:999px;font-size:12px;font-weight:650}}
.cache-stats{{display:grid;grid-template-columns:repeat(auto-fit,minmax(140px,1fr));gap:12px;margin:0 0 16px}}
.cache-stat{{background:#faf8f5;border:1px solid #eee;border-radius:12px;padding:12px 14px}}
.cache-stat .l{{font-size:11px;color:#6b7280;letter-spacing:.02em}}
.cache-stat .v{{font-size:22px;font-weight:700;font-variant-numeric:tabular-nums;margin-top:6px;letter-spacing:-.02em}}
.cache-stat .s{{font-size:11px;color:#6b7280;margin-top:6px}}
.cache-rounds td.mono,.cache-rounds th,.mono{{font-variant-numeric:tabular-nums}}
.cache-chart-wrap{{margin-top:18px;padding-top:8px;border-top:1px solid #eee}}
.cache-chart-title{{font-size:14px;font-weight:650;margin-bottom:8px}}
.cache-legend{{display:flex;gap:14px;flex-wrap:wrap;font-size:12px;color:#555;margin-bottom:10px}}
.cache-legend i.lg{{display:inline-block;width:10px;height:10px;border-radius:2px;margin-right:6px;vertical-align:middle}}
.cache-legend i.read{{background:#5a7d4e}}.cache-legend i.write{{background:#d97706}}.cache-legend i.uncached{{background:#9ca3af}}
.cache-chart{{display:flex;align-items:flex-end;gap:10px;height:220px;padding:8px 4px 0;border-bottom:1px solid #e5e7eb}}
.cache-bar-col{{flex:1;min-width:36px;max-width:80px;height:100%;display:flex;flex-direction:column;align-items:center}}
.cache-bar{{width:70%;flex:1;display:flex;flex-direction:column-reverse;justify-content:flex-start;background:#f3f4f6;border-radius:6px 6px 0 0;overflow:hidden}}
.cache-bar .seg{{width:100%}}.cache-bar .seg.read{{background:#5a7d4e}}.cache-bar .seg.write{{background:#d97706}}.cache-bar .seg.uncached{{background:#9ca3af}}
.cache-bar-label{{font-size:11px;color:#6b7280;margin-top:6px}}
</style></head><body>
<h1>Kimi-K3 模型接入功能测试报告</h1>
<div class="meta">
  Provider: {html.escape(PROVIDER)} · Protocol: {html.escape(PROTOCOL)}<br/>
  生成时间: {html.escape(generated_at.isoformat(timespec='seconds'))}
</div>
<section class="card">
  <h2 class="{'ok' if all_pass else 'bad'}">{'总体结论：功能检测通过' if all_pass else '总体结论：功能检测未通过 / 存疑'}</h2>
  <table>
    <thead><tr><th>模型</th><th>判定</th><th>得分</th><th>子项</th><th>TTFT p50</th><th>E2E p50</th><th>摘要</th><th>错误用例</th><th>导出</th></tr></thead>
    <tbody>{''.join(rows)}</tbody>
  </table>
</section>
{_failed_cases_summary_section(results)}
{''.join(cap_sections)}
{footer}
</body></html>
"""
    out_path.write_text(doc, encoding="utf-8")



def print_summary_table(results: list[dict[str, Any]]) -> None:
    print("\n" + "=" * 96)
    print("kimi-k3 · 模型接入检测汇总（能力项）")
    print(f"Base URL: {get_base_url()} | Provider: {PROVIDER}")
    print("=" * 96)
    print(f"{'model':28} {'verdict':12} {'score':7} {'conf':6} {'checks':8}")
    print("-" * 96)
    for r in results:
        j = r["judgment"]
        print(
            f"{r['model']:28} {j['verdict']:12} {j['score']:>3}/100 {j['confidence']:6.2f} "
            f"{j['passed']}/{j['total']:<6}"
        )
        print(f"  {j['summary'][:160]}")
        tp = j.get("thinking_param") or {}
        if tp:
            print(f"  思考生效 + 参数约束: {tp.get('verdict')} · {tp.get('summary')}")
        cache_j = j.get("cache") or {}
        if cache_j and not cache_j.get("skipped"):
            print(f"  缓存命中率: {cache_j.get('verdict')} · {cache_j.get('summary')}")
        print(f"  export: {r['export_path']}")
        if r.get("inputs_path"):
            print(f"  inputs: {r['inputs_path']}")
    print("=" * 96)


def main() -> int:
    parser = argparse.ArgumentParser(
        description="kimi-k3 功能检测（能力项）",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "运行模式:\n"
            "  --dry-run  不发真实请求，本地桩数据演练（零费用）\n"
            "  --smoke    低成本冒烟（必过项 + 缩水缓存）；真实调用无需 --yes\n"
            "  --yes      确认产生费用；仅完整模式需要，缺少则退出\n"
            "\n"
            "示例:\n"
            "  python3 test_kimi_k3_models.py --dry-run\n"
            "  SUPPLIER_NAME='your-name' API_KEY='sk-XXXX' \\\n"
            "    BASE_URL='https://your-gateway.example/v1' \\\n"
            "    python3 test_kimi_k3_models.py --smoke\n"
            "  SUPPLIER_NAME='your-name' API_KEY='sk-XXXX' \\\n"
            "    BASE_URL='https://your-gateway.example/v1' \\\n"
            "    python3 test_kimi_k3_models.py --yes\n"
        ),
    )
    parser.add_argument(
        "--api-key",
        default=None,
        help="网关密钥（等价于环境变量 API_KEY；真实跑测必填）",
    )
    parser.add_argument(
        "--base-url",
        default=None,
        help=f"OpenAI 兼容 Base（等价于 BASE_URL；默认 {DEFAULT_BASE_URL}）",
    )
    parser.add_argument(
        "--supplier-name",
        default=None,
        help="结果子目录名（等价于 SUPPLIER_NAME；默认 unknown）",
    )
    parser.add_argument("--models", nargs="+", default=None, help="模型列表（默认 kimi-k3）")
    parser.add_argument("--out-dir", default=str(RESULTS_DIR / "kimi-k3"))
    parser.add_argument("--sleep", type=float, default=0.5)
    parser.add_argument(
        "--smoke",
        action="store_true",
        help="冒烟：低成本子集（必过能力 + 缩水缓存）；真实调用无需 --yes",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="不发真实 HTTP，用本地桩数据走完整流程（零费用）",
    )
    parser.add_argument("--print-request", action="store_true", help="打印请求摘要")
    parser.add_argument(
        "--yes",
        action="store_true",
        help="确认产生费用；仅完整模式需要（非 dry-run/非 smoke 时缺少则退出）",
    )
    args = parser.parse_args()
    apply_runtime_env(
        api_key=args.api_key,
        base_url=args.base_url,
        supplier_name=args.supplier_name,
    )

    models = args.models or list(DEFAULT_MODELS)
    print_request = bool(args.print_request or args.smoke)

    if not args.dry_run and not get_api_key():
        print("错误: 请用 --api-key 传入密钥，或设置环境变量 API_KEY", file=sys.stderr)
        return 2

    print("计划执行:")
    print(f"  名称         : {get_supplier_name()}")
    print(f"  Base URL     : {get_base_url()}")
    print(f"  Provider     : {PROVIDER}")
    print(f"  Models ({len(models)}): {', '.join(models)}")
    print("  每模型请求   : 1 探活 + 功能 + 思考/参数 + Prefix Cache 命中率")
    if args.dry_run:
        print("  模式         : DRY-RUN")
    elif args.smoke:
        print("  模式         : SMOKE（缓存用更小前缀/轮次）")
    else:
        print("  模式         : FULL（功能 + 思考/参数 + 缓存命中率）")

    need_confirm = (not args.dry_run) and (not args.smoke) and (not args.yes)
    if need_confirm:
        print(
            "\n将产生真实请求费用。确认请加 --yes，或先:\n"
            "  python3 test_kimi_k3_models.py --smoke\n",
            file=sys.stderr,
        )
        return 2

    run_stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    out_dir = Path(args.out_dir) / supplier_dirname() / f"run-{run_stamp}"
    out_dir.mkdir(parents=True, exist_ok=True)
    print(f"  结果目录     : {out_dir}")

    results: list[dict[str, Any]] = []
    for i, model in enumerate(models):
        print(f"\n>>> [{i + 1}/{len(models)}] testing {model} ...", flush=True)
        try:
            result = run_model(
                model,
                out_dir,
                dry_run=args.dry_run,
                smoke=args.smoke,
                print_request=print_request and not args.dry_run,
            )
        except Exception as e:  # noqa: BLE001
            result = {
                "model": model,
                "provider": PROVIDER,
                "protocol": PROTOCOL,
                "supplier_name": get_supplier_name(),
                "base_url": get_base_url(),
                "run_id": "-",
                "export_path": "-",
                "inputs_path": "-",
                "capabilities": [],
                "errors": [str(e)],
                "http_ok": 0,
                "http_total": 1,
                "aborted_reason": str(e),
                "cache_rounds_planned": 0,
                "cache_requests_per_round": 0,
                "cache_rounds_executed": 0,
                "judgment": {
                    "detect_id": "kimi_k3_admission",
                    "detect_name": "Kimi-K3 接入检测（能力项）",
                    "verdict": "fail",
                    "score": 0,
                    "confidence": 0.3,
                    "passed": 0,
                    "total": len(CHECK_WEIGHTS),
                    "summary": f"执行异常: {e}",
                    "checks": [],
                    "gate_failures": ["exception"],
                    "creates": [],
                    "reads": [],
                    "latencies_ms": [],
                    "thinking_param": {
                        "passed": 0,
                        "total": 0,
                        "verdict": "fail",
                        "summary": f"执行异常: {e}",
                    },
                },
            }
        results.append(result)
        j = result["judgment"]
        print(
            f"    功能 {j['verdict']} · score {j['score']}/100 · conf {j['confidence']:.2f} · "
            f"{j['passed']}/{j['total']}",
            flush=True,
        )
        tp = j.get("thinking_param") or {}
        if tp:
            print(
                f"    思考生效 + 参数约束 {tp.get('verdict')} · {tp.get('summary')}",
                flush=True,
            )
        cache_j = j.get("cache") or {}
        if cache_j and not cache_j.get("skipped"):
            rate = cache_j.get("hit_rate")
            rate_s = f"{rate * 100:.1f}%" if isinstance(rate, (int, float)) else "—"
            print(
                f"    缓存命中率 {cache_j.get('verdict')} · hit_rate={rate_s} · "
                f"{cache_j.get('summary')}",
                flush=True,
            )
        _print_capability_logs(
            result.get("capabilities") or [],
            requested_model=result.get("model"),
        )
        if i < len(models) - 1 and args.sleep > 0 and not args.dry_run:
            time.sleep(args.sleep)

    print_summary_table(results)
    summary_json = out_dir / "summary.json"
    summary_json.write_text(json.dumps(results, ensure_ascii=False, indent=2), encoding="utf-8")
    report_html = out_dir / "kimi-k3-model-test-report.html"
    render_html_report(results, report_html)

    print(f"\n结果目录: {out_dir}")
    print(f"汇总 JSON: {summary_json}")
    print(f"测试报告: {report_html}")
    func_ok = all(r["judgment"]["verdict"] == "pass" for r in results)
    tp_ok = all(
        (r["judgment"].get("thinking_param") or {}).get("verdict", "pass") == "pass"
        for r in results
    )
    cache_ok = all(
        (r["judgment"].get("cache") or {}).get("skipped")
        or (r["judgment"].get("cache") or {}).get("verdict", "pass") == "pass"
        for r in results
    )
    return 0 if func_ok and tp_ok and cache_ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
