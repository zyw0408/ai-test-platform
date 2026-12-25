#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
脚本名称: probe_messages_usage_capture.py
功能描述: 把 Anthropic Messages 流式响应的关键计费/收敛信息压成一条记录，
          逐字段对比多个渠道（如「官key渠道」vs「中转渠道」）是否一致。

产出记录形态（与手工抓包同款）:
    {
      "stream_end": "eof",
      "finish_reason": "tool_use",
      "end_marker_received": true,
      "usage": {
        "message_delta": {"input_tokens": 158, "output_tokens": 119,
                          "cache_creation_input_tokens": 0, "cache_read_input_tokens": 0},
        "message_start": {"input_tokens": 0, "output_tokens": 0,
                          "cache_creation_input_tokens": 0, "cache_read_input_tokens": 0}
      },
      "usage_capture": "captured"
    }

关注点（这也是本脚本存在的理由）:
  1. usage 到底落在哪个事件 —— message_start（Anthropic 规范：输入侧在 start）
     还是 message_delta（部分网关/上游把整份 usage 后置）。
  2. usage 字段集合 —— 有没有 cache_creation_input_tokens /
     server_tool_use / service_tier 这些差一个字段就差一份口径的键。
  3. 结束收敛 —— stop_reason 是否 tool_use、message_stop 结束标记是否收到、
     连接是正常 EOF 还是被掐断/超时。

用法:
    # 离线自检（不联网）
    python scripts/probe_messages_usage_capture.py --self-test

    # 对 252（智帧中转）与 316（智谱官key）各打一发，强制 tool_use
    python scripts/probe_messages_usage_capture.py --channels 252,316 --model glm-5.3-flash

    # 换个模型 / 调输出预算 / 指定落盘位置
    python scripts/probe_messages_usage_capture.py --channels 252,316 \
        --model glm-5.3-flash --max-tokens 256 --out results/xxx.json

范围与纪律:
  * 只发 Anthropic Messages 流式请求（/v1/messages），因为目标记录就是这套事件；
  * 每个渠道默认 1 发，不做重复轮次、不并发、不扩测；
  * Key 只在内存里拼接渠道号，任何输出都不落 Key 片段。
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

try:
    import site_creds
except Exception:  # pragma: no cover
    site_creds = None

GATEWAY = "https://pinducloud.com.cn"
MODEL = "glm-5.3-flash"
PROMPT = "调用 get_time 工具查询当前时间。"
TOOL = {
    "name": "get_time",
    "description": "get current time",
    "input_schema": {
        "type": "object",
        "properties": {"tz": {"type": "string", "description": "timezone"}},
        "required": [],
    },
}
TIMEOUT = 180
MAX_TOKENS = 256
TEMPERATURE = 0


# --------------------------------------------------------------------------- #
# 凭据：只读环境变量 / 注册表 / .secrets，输出永不回显
# --------------------------------------------------------------------------- #
def _env_or_registry(name: str):
    v = os.getenv(name)
    if v:
        return v.strip()
    if sys.platform == "win32":
        try:
            import winreg
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Environment") as k:
                val, _ = winreg.QueryValueEx(k, name)
                return (val or "").strip() or None
        except Exception:
            return None
    return None


def base_key() -> str:
    if site_creds is not None:
        try:
            k = site_creds.resolve("cn", "token")
            if k:
                return k
        except Exception:
            pass
    for name in ("PINDU_CN_TOKEN", "NEWAPI_ADMIN_KEY", "NEWAPI_KEY", "API_KEY"):
        v = _env_or_registry(name)
        if v:
            return v
    raise RuntimeError("未找到推理 Key（PINDU_CN_TOKEN / NEWAPI_ADMIN_KEY）")


def pinned_key(raw: str, channel: int) -> str:
    """NewAPI 渠道钉住约定：<base>[-<old-channel>] + '-' + <channel>。"""
    parts = (raw or "").strip().split("-")
    if len(parts) >= 3 and parts[-1].isdigit():
        base = "-".join(parts[:-1])
    else:
        base = (raw or "").strip()
    return "%s-%d" % (base, channel)


def mask(key: str) -> str:
    return "<masked>"


# --------------------------------------------------------------------------- #
# 请求
# --------------------------------------------------------------------------- #
def build_payload(model: str, max_tokens: int, temperature: float, tool_choice: str) -> dict:
    payload = {
        "model": model,
        "max_tokens": max_tokens,
        "temperature": temperature,
        "stream": True,
        "messages": [{"role": "user", "content": PROMPT}],
        "tools": [TOOL],
    }
    if tool_choice == "any":
        payload["tool_choice"] = {"type": "any"}
    elif tool_choice == "tool":
        payload["tool_choice"] = {"type": "tool", "name": TOOL["name"]}
    return payload


def _headers(key: str) -> dict:
    return {
        "Authorization": "Bearer " + key,
        "Content-Type": "application/json",
        "Accept": "text/event-stream",
        "Cache-Control": "no-cache",
        "anthropic-version": "2023-06-01",
        "User-Agent": "dsh-probe/messages-usage-capture",
    }


def _pick_headers(hdrs) -> dict:
    keep = ("x-oneapi-request-id", "x-request-id", "request-id", "x-new-api-request-id",
            "content-type", "x-upstream-model", "x-oneapi-channel-id", "server")
    out = {}
    for k, v in (hdrs or {}).items():
        if k.lower() in keep:
            out[k.lower()] = v
    return out


def call_arm(channel: int, model: str, payload: dict, timeout: float,
             base: str = GATEWAY) -> dict:
    key = pinned_key(base_key(), channel)
    url = base.rstrip("/") + "/v1/messages"
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(url, data=data, headers=_headers(key), method="POST")

    rec = {
        "channel": channel,
        "model": model,
        "protocol": "anthropic-messages",
        "url": url,
        "request_body": payload,
        "key": mask(key),
        "status": None,
        "headers": {},
        "elapsed_s": None,
        "ttft_s": None,
        "stream_end": None,
        "end_marker_received": False,
        "message_stop_received": False,
        "done_marker_received": False,
        "finish_reason": None,
        "usage": {"message_start": None, "message_delta": None, "message_delta_all": []},
        "usage_capture": "missing",
        "event_counts": {},
        "event_order": [],
        "content_blocks": [],
        "tool_use": None,
        "error": None,
        "raw_sse": [],
    }
    t0 = time.time()
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            rec["status"] = resp.status
            rec["headers"] = _pick_headers(dict(resp.headers))
            for raw in resp:
                line = raw.decode("utf-8", "replace").rstrip("\r\n")
                if rec["ttft_s"] is None and line.strip():
                    rec["ttft_s"] = round(time.time() - t0, 3)
                rec["raw_sse"].append(line)
                parsed = parse_sse_line(line)
                if parsed == "DONE":
                    rec["done_marker_received"] = True
                    continue
                if not isinstance(parsed, dict):
                    continue
                absorb_event(rec, parsed)
        rec["stream_end"] = "eof"
    except urllib.error.HTTPError as e:
        rec["status"] = e.code
        rec["headers"] = _pick_headers(dict(e.headers or {}))
        try:
            rec["error"] = e.read().decode("utf-8", "replace")[:1500]
        except Exception:
            rec["error"] = "HTTPError (body unreadable)"
        rec["stream_end"] = "http_error"
    except Exception as e:  # 超时 / 连接重置 / 读中断
        rec["error"] = "%s: %s" % (type(e).__name__, e)
        rec["stream_end"] = "interrupted" if rec["event_order"] else "connect_error"
    rec["elapsed_s"] = round(time.time() - t0, 3)
    finalize(rec)
    return rec


# --------------------------------------------------------------------------- #
# SSE 解析与聚合
# --------------------------------------------------------------------------- #
def parse_sse_line(line: str):
    s = (line or "").strip()
    if not s or s.startswith(":") or s.startswith("event:"):
        return None
    if not s.startswith("data:"):
        return None
    body = s[5:].strip()
    if body == "[DONE]":
        return "DONE"
    try:
        return json.loads(body)
    except Exception:
        return None


def absorb_event(rec: dict, ev: dict) -> None:
    typ = ev.get("type") or "<none>"
    rec["event_counts"][typ] = rec["event_counts"].get(typ, 0) + 1

    if typ == "message_start":
        rec["event_order"].append("message_start")
        usage = (ev.get("message") or {}).get("usage")
        rec["usage"]["message_start"] = usage if isinstance(usage, dict) else None
        for block in (ev.get("message") or {}).get("content") or []:
            if isinstance(block, dict):
                rec["content_blocks"].append(block.get("type"))
    elif typ == "content_block_start":
        block = ev.get("content_block") or {}
        rec["content_blocks"].append(block.get("type"))
        if block.get("type") == "tool_use":
            rec["tool_use"] = {"name": block.get("name"), "input": block.get("input")}
    elif typ == "content_block_delta":
        delta = ev.get("delta") or {}
        if delta.get("type") == "input_json_delta":
            pass  # 输入增量拼装不是本脚本关注点
    elif typ == "message_delta":
        rec["event_order"].append("message_delta")
        usage = ev.get("usage")
        if isinstance(usage, dict):
            rec["usage"]["message_delta_all"].append(usage)
            rec["usage"]["message_delta"] = usage
        delta = ev.get("delta") or {}
        if delta.get("stop_reason"):
            rec["finish_reason"] = delta.get("stop_reason")
    elif typ == "message_stop":
        rec["event_order"].append("message_stop")
        rec["message_stop_received"] = True
        rec["end_marker_received"] = True
    elif typ == "error":
        rec["error"] = ev.get("error") or ev


def finalize(rec: dict) -> None:
    """收敛 usage_capture 与 end marker 语义。"""
    if rec["end_marker_received"]:
        pass
    elif rec["done_marker_received"]:
        rec["end_marker_received"] = True  # 少数网关用 [DONE] 收尾

    start, delta = rec["usage"]["message_start"], rec["usage"]["message_delta"]
    if isinstance(start, dict) and isinstance(delta, dict):
        rec["usage_capture"] = "captured"
    elif isinstance(start, dict) or isinstance(delta, dict):
        rec["usage_capture"] = "partial"
    else:
        rec["usage_capture"] = "missing"

    # 便于对比的扁平视图
    rec["usage_keys"] = {
        "message_start": sorted(start) if isinstance(start, dict) else [],
        "message_delta": sorted(delta) if isinstance(delta, dict) else [],
    }
    rec["usage_numbers"] = {
        "input_tokens": _num(delta, "input_tokens"),
        "output_tokens": _num(delta, "output_tokens"),
        "cache_creation_input_tokens": _num(delta, "cache_creation_input_tokens"),
        "cache_read_input_tokens": _num(delta, "cache_read_input_tokens"),
    }


def _num(d, key):
    v = (d or {}).get(key) if isinstance(d, dict) else None
    return v if isinstance(v, (int, float)) else None


# --------------------------------------------------------------------------- #
# 对比
# --------------------------------------------------------------------------- #
CACHE_KEYS = ("cache_creation_input_tokens", "cache_read_input_tokens")
EXTRA_KEYS = ("server_tool_use", "service_tier", "cache_creation")


def compare(arms: list) -> dict:
    if len(arms) < 2:
        return {"rows": [], "verdicts": ["单渠道，无需对比"]}
    base, *others = arms
    rows, verdicts = [], []

    def add(field, values, same):
        rows.append({"field": field, "values": values, "same": same})

    add("HTTP status", [a["status"] for a in arms],
        len({a["status"] for a in arms}) == 1)
    add("stream_end", [a["stream_end"] for a in arms],
        len({a["stream_end"] for a in arms}) == 1)
    add("end_marker_received", [a["end_marker_received"] for a in arms],
        len({a["end_marker_received"] for a in arms}) == 1)
    add("finish_reason", [a["finish_reason"] for a in arms],
        len({a["finish_reason"] for a in arms}) == 1)
    add("usage_capture", [a["usage_capture"] for a in arms],
        len({a["usage_capture"] for a in arms}) == 1)
    add("usage.message_start keys",
        [",".join(a["usage_keys"]["message_start"]) or "-" for a in arms],
        len({tuple(a["usage_keys"]["message_start"]) for a in arms}) == 1)
    add("usage.message_delta keys",
        [",".join(a["usage_keys"]["message_delta"]) or "-" for a in arms],
        len({tuple(a["usage_keys"]["message_delta"]) for a in arms}) == 1)
    add("input_tokens", [a["usage_numbers"]["input_tokens"] for a in arms],
        len({a["usage_numbers"]["input_tokens"] for a in arms}) == 1)
    add("output_tokens", [a["usage_numbers"]["output_tokens"] for a in arms],
        len({a["usage_numbers"]["output_tokens"] for a in arms}) == 1)

    def has(a, key):
        return key in (a["usage_keys"]["message_delta"] or []) or \
               key in (a["usage_keys"]["message_start"] or [])

    for key in CACHE_KEYS + EXTRA_KEYS:
        vals = [has(a, key) for a in arms]
        add("字段 " + key, vals, len(set(vals)) == 1)

    # 人类可读结论
    key_sets_same = rows[5]["same"] and rows[6]["same"]
    if not key_sets_same:
        verdicts.append("usage 字段集合不一致：各家上报口径不同（缺字段/多字段），按字段逐项对账")
    else:
        verdicts.append("usage 字段集合一致")

    ins = [a["usage_numbers"]["input_tokens"] for a in arms]
    if all(isinstance(x, (int, float)) for x in ins):
        spread = max(ins) - min(ins)
        verdicts.append(
            "输入侧 token 差 %d（%s）：%s" % (
                spread, " / ".join(str(x) for x in ins),
                "同一计费口径" if spread <= 2 else "输入侧口径不一致，需查模板/工具定义注入"))
    else:
        verdicts.append("输入侧 token 有缺失值，无法对比")

    outs = [a["usage_numbers"]["output_tokens"] for a in arms]
    if all(isinstance(x, (int, float)) for x in outs):
        verdicts.append("输出侧 token %s：生成长度随推理过程浮动，仅作量级参考" %
                        (" / ".join(str(x) for x in outs)))

    if len({a["finish_reason"] for a in arms}) > 1:
        verdicts.append("stop_reason 不一致：有的正常 tool_use，有的被 max_tokens / 异常截断")
    if any(not a["end_marker_received"] for a in arms):
        verdicts.append("有渠道未收到 message_stop 结束标记，客户端可能误判截断")

    return {"rows": rows, "verdicts": verdicts}


# --------------------------------------------------------------------------- #
# 渲染
# --------------------------------------------------------------------------- #
def render(arms: list, cmp: dict) -> str:
    lines = []
    chans = " vs ".join("ch%d" % a["channel"] for a in arms)
    lines.append("=" * 78)
    lines.append("Messages 流式 usage 抓取 —— %s ｜ model=%s" % (chans, arms[0]["model"]))
    lines.append("=" * 78)
    for a in arms:
        lines.append("")
        lines.append("--- channel %d ---" % a["channel"])
        lines.append("  status            : %s" % a["status"])
        lines.append("  stream_end        : %s" % a["stream_end"])
        lines.append("  finish_reason     : %s" % a["finish_reason"])
        lines.append("  end_marker        : %s (message_stop=%s, [DONE]=%s)" % (
            a["end_marker_received"], a["message_stop_received"], a["done_marker_received"]))
        lines.append("  usage_capture     : %s" % a["usage_capture"])
        lines.append("  usage.message_start: %s" % json.dumps(
            a["usage"]["message_start"], ensure_ascii=False))
        lines.append("  usage.message_delta: %s" % json.dumps(
            a["usage"]["message_delta"], ensure_ascii=False))
        if len(a["usage"]["message_delta_all"]) > 1:
            lines.append("  message_delta 帧数 : %d" % len(a["usage"]["message_delta_all"]))
        lines.append("  events            : %s" % json.dumps(a["event_counts"], ensure_ascii=False))
        if a["tool_use"]:
            lines.append("  tool_use          : %s" % json.dumps(a["tool_use"], ensure_ascii=False))
        lines.append("  elapsed / ttft    : %ss / %ss" % (a["elapsed_s"], a["ttft_s"]))
        if a["error"]:
            lines.append("  error             : %s" % str(a["error"])[:300])

    if cmp.get("rows"):
        lines.append("")
        lines.append("字段对比")
        head = "% -34s %s" % ("字段", "  ".join("ch%d" % a["channel"] for a in arms))
        lines.append(head)
        for r in cmp["rows"]:
            vals = "  ".join(str(v) for v in r["values"])
            lines.append("  %-32s %s   %s" % (r["field"], vals, "SAME" if r["same"] else "DIFF"))
        lines.append("")
        lines.append("结论")
        for v in cmp["verdicts"]:
            lines.append("  * " + v)
    return "\n".join(lines)


# --------------------------------------------------------------------------- #
# 自检
# --------------------------------------------------------------------------- #
FIXTURE_A = [
    'event: message_start',
    'data: {"type":"message_start","message":{"id":"msg_a","usage":{"input_tokens":0,"output_tokens":0,"cache_creation_input_tokens":0,"cache_read_input_tokens":0},"content":[]}}',
    '',
    'event: content_block_start',
    'data: {"type":"content_block_start","index":0,"content_block":{"type":"tool_use","id":"t1","name":"get_time","input":{}}}',
    '',
    'event: message_delta',
    'data: {"type":"message_delta","delta":{"stop_reason":"tool_use"},"usage":{"input_tokens":158,"output_tokens":119,"cache_creation_input_tokens":0,"cache_read_input_tokens":0}}',
    '',
    'event: message_stop',
    'data: {"type":"message_stop"}',
]

FIXTURE_B = [
    'event: message_start',
    'data: {"type":"message_start","message":{"id":"msg_b","usage":{"input_tokens":0,"output_tokens":0},"content":[]}}',
    '',
    'event: content_block_start',
    'data: {"type":"content_block_start","index":0,"content_block":{"type":"tool_use","id":"t2","name":"get_time","input":{}}}',
    '',
    'event: message_delta',
    'data: {"type":"message_delta","delta":{"stop_reason":"tool_use"},"usage":{"input_tokens":159,"output_tokens":87,"cache_read_input_tokens":0,"server_tool_use":{"web_search_requests":0},"service_tier":"standard"}}',
    '',
    'event: message_stop',
    'data: {"type":"message_stop"}',
]


def self_test() -> int:
    arms = []
    for ch, fixture in ((252, FIXTURE_A), (316, FIXTURE_B)):
        rec = {
            "channel": ch, "model": MODEL, "status": 200, "headers": {}, "elapsed_s": 0.0,
            "ttft_s": 0.0, "stream_end": "eof", "end_marker_received": False,
            "message_stop_received": False, "done_marker_received": False,
            "finish_reason": None,
            "usage": {"message_start": None, "message_delta": None, "message_delta_all": []},
            "usage_capture": "missing", "event_counts": {}, "event_order": [],
            "content_blocks": [], "tool_use": None, "error": None, "raw_sse": [],
        }
        for line in fixture:
            parsed = parse_sse_line(line)
            if parsed == "DONE":
                rec["done_marker_received"] = True
            elif isinstance(parsed, dict):
                absorb_event(rec, parsed)
        finalize(rec)
        arms.append(rec)

    assert arms[0]["finish_reason"] == "tool_use", arms[0]["finish_reason"]
    assert arms[0]["end_marker_received"] is True
    assert arms[0]["usage_capture"] == "captured"
    assert arms[0]["usage"]["message_delta"]["input_tokens"] == 158
    assert "cache_creation_input_tokens" in arms[0]["usage_keys"]["message_delta"]
    assert "cache_creation_input_tokens" not in arms[1]["usage_keys"]["message_delta"]
    assert "server_tool_use" in arms[1]["usage_keys"]["message_delta"]

    cmp = compare(arms)
    by_field = {r["field"]: r for r in cmp["rows"]}
    assert by_field["finish_reason"]["same"] is True
    assert by_field["input_tokens"]["same"] is False
    assert by_field["usage.message_delta keys"]["same"] is False
    assert by_field["字段 cache_creation_input_tokens"]["same"] is False
    assert by_field["字段 server_tool_use"]["same"] is False
    print("[self-test] PASS —— 解析 / 聚合 / 对比 三条链路均按预期工作")
    print(render(arms, cmp))
    return 0


# --------------------------------------------------------------------------- #
# main
# --------------------------------------------------------------------------- #
def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Anthropic Messages 流式 usage + 结束标记抓取与多渠道路由对比")
    ap.add_argument("--channels", default="252,316", help="渠道号，逗号分隔（默认 252,316）")
    ap.add_argument("--model", default=MODEL)
    ap.add_argument("--base", default=os.getenv("GATEWAY_URL") or GATEWAY)
    ap.add_argument("--max-tokens", type=int, default=MAX_TOKENS)
    ap.add_argument("--temperature", type=float, default=TEMPERATURE)
    ap.add_argument("--tool-choice", choices=["any", "tool", "auto"], default="any")
    ap.add_argument("--timeout", type=float, default=TIMEOUT)
    ap.add_argument("--out", default="", help="原始记录落盘路径（JSON）")
    ap.add_argument("--self-test", action="store_true")
    args = ap.parse_args(argv)

    if args.self_test:
        return self_test()

    channels = [int(x.strip()) for x in args.channels.split(",") if x.strip()]
    payload = build_payload(args.model, args.max_tokens, args.temperature, args.tool_choice)

    arms = []
    for ch in channels:
        arm = call_arm(ch, args.model, payload, args.timeout, args.base)
        arms.append(arm)

    cmp = compare(arms)
    print(render(arms, cmp))

    if args.out:
        out = Path(args.out)
        out.parent.mkdir(parents=True, exist_ok=True)
        artifact = {
            "generated_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
            "gateway": args.base,
            "model": args.model,
            "protocol": "anthropic-messages",
            "payload": payload,
            "arms": arms,
            "compare": cmp,
        }
        out.write_text(json.dumps(artifact, ensure_ascii=False, indent=2), encoding="utf-8")
        print("\n[artifact] %s" % out)

    # 退出码：任一臂非 200 / 无结束标记 / 无 usage 即非 0，方便 CI 判失败
    ok = all(a["status"] == 200 and a["end_marker_received"] and a["usage_capture"] != "missing"
             for a in arms)
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
