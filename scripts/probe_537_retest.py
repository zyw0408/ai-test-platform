#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""537 复测探针：Responses 契约（store 参数） + Messages usage（thinking_tokens）。

背景（报告 2026/12/22 的两条不通过原因）：
  1. 契约测试 Responses 协议 4 个用例全部 HTTP 400，provider_type: responses_store_unsupported；
  2. Usage 校验 Messages 协议缺 usage.output_tokens_details.thinking_tokens（4/4 样本缺失）。

本探针只回答这两个问题，外加三协议各一发冒烟：
  contracts : Responses 结构化输出 / 工具调用 / 响应结构 / 多轮对话（均带 store=true）
              + 结构化输出那一发再补一条 store=false 对照，用于区分「store 被拒」与「请求本身不合法」
  usage     : Messages 流式带 thinking，逐层抓 usage（含 output_tokens_details）
  smoke     : chat/messages/responses 各一发非流式
  all       : 以上全部（默认）

用法：
  python scripts/probe_537_retest.py --channel 537 --model deepseek-v4.1-flash-1214 --case all \
      --out reports/2026-12/537_retest_raw.json

纪律：凭据只从环境变量 / 注册表 / .secrets 读取并按渠道号钉住，输出全程脱敏；
      不做并发、不做复跑、不发本文件未列明的请求。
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
TIMEOUT = 180.0


# --------------------------------------------------------------------------- #
# 凭据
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
    for name in ("PINDU_CN_TOKEN", "NEWAPI_ADMIN_KEY", "NEWAPI_ADMIN_TOKEN", "NEWAPI_KEY", "API_KEY"):
        v = _env_or_registry(name)
        if v:
            return v
    raise RuntimeError("未找到推理 Key（PINDU_CN_TOKEN / NEWAPI_ADMIN_KEY）")


def pinned_key(raw: str, channel: str) -> str:
    base = (raw or "").strip()
    parts = base.split("-")
    if len(parts) >= 3 and parts[-1].isdigit():
        base = "-".join(parts[:-1])
    return "%s-%s" % (base, channel)


def mask(key: str) -> str:
    return "<masked>"


# --------------------------------------------------------------------------- #
# 请求
# --------------------------------------------------------------------------- #
def post(base: str, path: str, payload: dict, key: str, stream: bool) -> dict:
    url = base.rstrip("/") + path
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    headers = {
        "Authorization": "Bearer " + key,
        "Content-Type": "application/json",
        "Accept": "text/event-stream" if stream else "application/json",
        "User-Agent": "dsh-probe/537-retest",
    }
    if path.startswith("/v1/messages"):
        headers["anthropic-version"] = "2023-06-01"
        headers["x-api-key"] = key
    req = urllib.request.Request(url, data=data, headers=headers, method="POST")

    rec = {
        "url": url,
        "stream": stream,
        "request_body": payload,
        "status": None,
        "headers": {},
        "elapsed_s": None,
        "ttft_s": None,
        "json": None,
        "sse_events": [],
        "sse_text_head": "",
        "error": None,
    }
    t0 = time.time()
    try:
        with urllib.request.urlopen(req, timeout=TIMEOUT) as resp:
            rec["status"] = resp.status
            rec["headers"] = {k.lower(): v for k, v in resp.headers.items()
                              if k.lower() in ("content-type", "x-oneapi-request-id",
                                               "x-request-id", "request-id", "x-new-api-request-id",
                                               "x-oneapi-channel-id", "x-upstream-model",
                                               "server", "date", "transfer-encoding")}
            if stream:
                raw_lines = []
                for raw in resp:
                    line = raw.decode("utf-8", "replace").rstrip("\r\n")
                    if rec["ttft_s"] is None and line.strip():
                        rec["ttft_s"] = round(time.time() - t0, 3)
                    raw_lines.append(line)
                rec["sse_text_head"] = "\n".join(raw_lines)[:4000]
                rec["sse_events"] = [x for x in raw_lines if x.startswith("data:")]
            else:
                body = resp.read().decode("utf-8", "replace")
                rec["sse_text_head"] = body[:4000]
                try:
                    rec["json"] = json.loads(body)
                except Exception:
                    rec["json"] = None
    except urllib.error.HTTPError as e:
        body = e.read().decode("utf-8", "replace")
        rec["status"] = e.code
        rec["headers"] = {k.lower(): v for k, v in (e.headers or {}).items()}
        rec["sse_text_head"] = body[:4000]
        try:
            rec["json"] = json.loads(body)
        except Exception:
            rec["json"] = None
    except Exception as e:  # 超时 / 连接重置 / 读中断
        rec["status"] = None
        rec["error"] = "%s: %s" % (type(e).__name__, e)
    rec["elapsed_s"] = round(time.time() - t0, 3)
    return rec


def sse_json_events(rec: dict) -> list:
    out = []
    for line in rec.get("sse_events") or []:
        payload = line[5:].strip()
        if not payload or payload == "[DONE]":
            continue
        try:
            out.append(json.loads(payload))
        except Exception:
            out.append({"__unparsable__": payload[:120]})
    return out


def error_of(rec: dict) -> dict:
    """把非 200 的关键信息压成一行，便于比对上一条报告的错误码。"""
    j = rec.get("json") or {}
    if not isinstance(j, dict):
        return {"raw": rec.get("sse_text_head", "")[:300]}
    err = j.get("error")
    if isinstance(err, dict):
        return {
            "provider_type": err.get("provider_type") or err.get("type"),
            "code": err.get("code"),
            "message": (err.get("message") or "")[:200],
        }
    return {"raw": json.dumps(j, ensure_ascii=False)[:300]}


# --------------------------------------------------------------------------- #
# 用例
# --------------------------------------------------------------------------- #
SCHEMA_STRUCT = {
    "type": "object",
    "additionalProperties": False,
    "required": ["marker"],
    "properties": {"marker": {"type": "string", "enum": ["STRUCT-OUTPUT"]}},
}

TOOL_SEARCH = {
    "type": "function",
    "name": "search_reference_materials",
    "description": "Search reference materials for information needed to answer the user's question.",
    "strict": True,
    "parameters": {
        "type": "object",
        "additionalProperties": False,
        "required": ["query"],
        "properties": {"query": {"type": "string", "description": "search query"}},
    },
}

TEXT_BLOCK = (
    "第二季度，平台整体交易额同比增长18.6%，但净利润同比下降7.2%。"
    "主要来自商家补贴与消费者优惠支出同比增长42%。"
)


def responses_struct_body(model: str, store: bool) -> dict:
    return {
        "model": model,
        "input": [{"role": "user", "content": [
            {"type": "input_text", "text": "请按 schema 输出结构化结果。"}]}],
        "instructions": "只输出符合 JSON Schema 的结构化结果。",
        "stream": True,
        "reasoning": {},
        "text": {"format": {"type": "json_schema", "name": "marker_result",
                            "strict": True, "schema": SCHEMA_STRUCT}},
        "store": store,
        "max_output_tokens": 1024,
    }


def responses_tools_body(model: str) -> dict:
    return {
        "model": model,
        "input": [{"role": "user", "content": [
            {"type": "input_text", "text": TEXT_BLOCK},
            {"type": "input_text",
             "text": "【注意】必须调用 search_reference_materials 后再回答：净利润下降的最主要原因是什么？"}]}],
        "instructions": "必须调用工具后再回答，回答不超过 50 字。",
        "stream": True,
        "reasoning": {},
        "tools": [TOOL_SEARCH],
        "store": True,
        "max_output_tokens": 1024,
    }


def responses_structure_body(model: str) -> dict:
    return {
        "model": model,
        "input": "1+1=? 只输出答案。",
        "stream": False,
        "store": True,
        "max_output_tokens": 64,
    }


def responses_multiturn_body(model: str) -> dict:
    return {
        "model": model,
        "input": [
            {"role": "user", "content": [{"type": "input_text", "text": "记住一个数字：731。"}]},
            {"role": "assistant", "content": [{"type": "output_text", "text": "好的，记住了：731。"}]},
            {"role": "user", "content": [{"type": "input_text", "text": "刚才让你记住的数字是多少？只输出数字。"}]},
        ],
        "instructions": "只回答数字。",
        "stream": False,
        "store": True,
        "max_output_tokens": 64,
    }


def messages_thinking_body(model: str) -> dict:
    return {
        "model": model,
        "max_tokens": 1024,
        "stream": True,
        "thinking": {"type": "adaptive", "display": "summarized"},
        "output_config": {"effort": "high"},
        "messages": [{"role": "user",
                      "content": "1 + 1 等于多少？只输出答案。"}],
    }


def smoke_chat_body(model: str) -> dict:
    return {"model": model, "messages": [{"role": "user", "content": "1+1=? 只输出答案。"}],
            "stream": False}


def smoke_messages_body(model: str) -> dict:
    return {"model": model, "max_tokens": 64,
            "messages": [{"role": "user", "content": "1+1=? 只输出答案。"}], "stream": False}


def smoke_responses_body(model: str) -> dict:
    return {"model": model, "input": "1+1=? 只输出答案。", "stream": False, "max_output_tokens": 64}


# --------------------------------------------------------------------------- #
# 判读
# --------------------------------------------------------------------------- #
def struct_verdict(rec: dict) -> dict:
    if rec["status"] != 200:
        return {"ok": False, "reason": "HTTP %s" % rec["status"], "error": error_of(rec)}
    events = sse_json_events(rec)
    text = ""
    completed = False
    for ev in events:
        t = ev.get("type") if isinstance(ev, dict) else None
        if t == "response.completed":
            completed = True
        if t == "response.output_text.delta" and isinstance(ev.get("delta"), str):
            text += ev["delta"]
    return {"ok": completed, "completed": completed, "text": text[:200],
            "event_count": len(events)}


def tools_verdict(rec: dict) -> dict:
    if rec["status"] != 200:
        return {"ok": False, "reason": "HTTP %s" % rec["status"], "error": error_of(rec)}
    events = sse_json_events(rec)
    names = []
    completed = False
    for ev in events:
        if not isinstance(ev, dict):
            continue
        t = ev.get("type")
        if t == "response.completed":
            completed = True
        if t in ("response.output_item.added", "response.output_item.done"):
            item = ev.get("item") or {}
            if item.get("type") == "function_call" and item.get("name"):
                names.append(item["name"])
    return {"ok": completed and bool(names), "tool_calls": sorted(set(names)),
            "completed": completed, "event_count": len(events)}


def structure_verdict(rec: dict) -> dict:
    if rec["status"] != 200:
        return {"ok": False, "reason": "HTTP %s" % rec["status"], "error": error_of(rec)}
    j = rec.get("json") or {}
    keys = sorted(j.keys()) if isinstance(j, dict) else []
    need = [k for k in ("id", "object", "model", "output", "usage", "status") if k in keys]
    return {"ok": len(need) >= 4, "keys": keys, "present": need,
            "output_types": [o.get("type") for o in (j.get("output") or [])
                             if isinstance(o, dict)] if isinstance(j, dict) else []}


def multiturn_verdict(rec: dict) -> dict:
    if rec["status"] != 200:
        return {"ok": False, "reason": "HTTP %s" % rec["status"], "error": error_of(rec)}
    j = rec.get("json") or {}
    text = ""
    if isinstance(j, dict):
        for item in j.get("output") or []:
            if isinstance(item, dict) and item.get("type") == "message":
                for c in item.get("content") or []:
                    if isinstance(c, dict) and isinstance(c.get("text"), str):
                        text += c["text"]
    return {"ok": "731" in text, "text": text[:200]}


def usage_verdict(rec: dict) -> dict:
    if rec["status"] != 200:
        return {"ok": False, "reason": "HTTP %s" % rec["status"], "error": error_of(rec)}
    events = sse_json_events(rec)
    starts, deltas = [], []
    for ev in events:
        if not isinstance(ev, dict):
            continue
        if ev.get("type") == "message_start":
            u = (ev.get("message") or {}).get("usage")
            if isinstance(u, dict):
                starts.append(u)
        elif ev.get("type") == "message_delta":
            u = ev.get("usage")
            if isinstance(u, dict):
                deltas.append(u)
    all_usage = starts + deltas
    keys = sorted({k for u in all_usage for k in u.keys()})
    found = None
    for u in all_usage:
        d = u.get("output_tokens_details")
        if isinstance(d, dict) and "thinking_tokens" in d:
            found = d["thinking_tokens"]
    return {
        "ok": found is not None,
        "thinking_tokens": found,
        "usage_keys": keys,
        "output_tokens_details": [u.get("output_tokens_details") for u in all_usage
                                   if "output_tokens_details" in u][:2],
        "usage_samples": all_usage[:2],
    }


def smoke_verdict(rec: dict) -> dict:
    return {"ok": rec["status"] == 200, "status": rec["status"],
            "error": None if rec["status"] == 200 else error_of(rec)}


# --------------------------------------------------------------------------- #
# main
# --------------------------------------------------------------------------- #
def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Responses store 契约 + Messages thinking_tokens 复测探针")
    ap.add_argument("--channel", default="537")
    ap.add_argument("--model", default="deepseek-v4.1-flash-1214")
    ap.add_argument("--base", default=os.getenv("GATEWAY_URL") or GATEWAY)
    ap.add_argument("--case", choices=["contracts", "usage", "smoke", "all"], default="all")
    ap.add_argument("--out", default="")
    ap.add_argument("--fail-on-verdict", action="store_true",
                    help="任一用例未达预期即返回 1；默认关闭（缺陷复现不算探针失败）")
    ap.add_argument("--key-file", default="",
                    help="从文件读推理 Key；给了就不再拼 -<channel> 后缀（用于不固定渠道的直测）")
    ap.add_argument("--no-pin", action="store_true",
                    help="用环境里的 Key 原样请求，不追加 -<channel> 后缀")
    args = ap.parse_args(argv)

    M = args.model
    if args.key_file:
        key = Path(args.key_file).read_text(encoding="utf-8").strip()
    elif args.no_pin:
        key = base_key()
    else:
        key = pinned_key(base_key(), args.channel)
    base = args.base

    plan = []
    if args.case in ("contracts", "all"):
        plan += [
            ("C1_responses_struct_store_true", "/v1/responses", responses_struct_body(M, True), True,
             struct_verdict),
            ("C1c_responses_struct_store_false", "/v1/responses", responses_struct_body(M, False), True,
             struct_verdict),
            ("C2_responses_tools_store_true", "/v1/responses", responses_tools_body(M), True,
             tools_verdict),
            ("C3_responses_structure_store_true", "/v1/responses", responses_structure_body(M), False,
             structure_verdict),
            ("C4_responses_multiturn_store_true", "/v1/responses", responses_multiturn_body(M), False,
             multiturn_verdict),
        ]
    if args.case in ("usage", "all"):
        plan += [
            ("C5_messages_thinking_usage", "/v1/messages", messages_thinking_body(M), True,
             usage_verdict),
        ]
    if args.case in ("smoke", "all"):
        plan += [
            ("S1_smoke_chat", "/v1/chat/completions", smoke_chat_body(M), False, smoke_verdict),
            ("S2_smoke_messages", "/v1/messages", smoke_messages_body(M), False, smoke_verdict),
            ("S3_smoke_responses", "/v1/responses", smoke_responses_body(M), False, smoke_verdict),
        ]

    print("=" * 78)
    print("渠道 %s | 模型 %s | 网关 %s | 凭据 %s | 用例 %s（共 %d 发）"
          % (args.channel, M, base, mask(key), args.case, len(plan)))
    print("=" * 78)

    results = []
    for idx, (name, path, payload, stream, judge) in enumerate(plan, 1):
        rec = post(base, path, payload, key, stream)
        verdict = judge(rec)
        results.append({"case": name, "path": path, "verdict": verdict,
                        "status": rec["status"], "elapsed_s": rec["elapsed_s"],
                        "ttft_s": rec["ttft_s"], "headers": rec["headers"],
                        "request_body": payload, "response_head": rec["sse_text_head"],
                        "error": rec["error"]})
        print("[%d/%d] %-38s HTTP=%s  %ss  %s"
              % (idx, len(plan), name, rec["status"], rec["elapsed_s"],
                 json.dumps(verdict, ensure_ascii=False)[:220]))

    print("\n---- 汇总 ----")
    summary = {
        "channel": args.channel,
        "model": M,
        "gateway": base,
        "captured_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        "responses_store_supported": None,
        "responses_contract": {},
        "messages_thinking_tokens": None,
        "smoke": {},
    }
    by = {r["case"]: r for r in results}
    if "C1_responses_struct_store_true" in by:
        st_true = by["C1_responses_struct_store_true"]["status"]
        st_false = by["C1c_responses_struct_store_false"]["status"]
        summary["responses_store_true_status"] = st_true
        summary["responses_store_false_status"] = st_false
        summary["responses_store_supported"] = (st_true == 200)
        summary["responses_store_note"] = (
            "store=true 与 store=false 都 200，store 被接受"
            if st_true == 200 and st_false == 200 else
            "store=true HTTP %s / store=false HTTP %s" % (st_true, st_false))
        for name in ("C1_responses_struct_store_true", "C2_responses_tools_store_true",
                     "C3_responses_structure_store_true", "C4_responses_multiturn_store_true"):
            if name in by:
                summary["responses_contract"][name] = {
                    "status": by[name]["status"], "ok": by[name]["verdict"].get("ok"),
                    "detail": by[name]["verdict"]}
    if "C5_messages_thinking_usage" in by:
        v = by["C5_messages_thinking_usage"]["verdict"]
        summary["messages_thinking_tokens"] = {
            "present": v.get("ok"), "value": v.get("thinking_tokens"),
            "usage_keys": v.get("usage_keys"), "status": by["C5_messages_thinking_usage"]["status"]}
    for name in ("S1_smoke_chat", "S2_smoke_messages", "S3_smoke_responses"):
        if name in by:
            summary["smoke"][name] = by[name]["status"]

    print(json.dumps(summary, ensure_ascii=False, indent=2))

    if args.out:
        out = Path(args.out)
        if not out.is_absolute():
            out = ROOT / out
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(json.dumps({"summary": summary, "results": results},
                                  ensure_ascii=False, indent=2), encoding="utf-8")
        print("\n[artifact] %s" % out)

    # 退出码约定（与 tools/ticket.py 对齐）：0 = 请求已执行完、结论已落盘；
    # 非 0 只表示探针自身失败（连不上、凭据错、压根没发出请求）。
    # 缺陷复现与否由 verdict / summary 表达，不再用退出码表达——否则验单会判成"脚本自身报错"。
    probe_failed = []
    for r in results:
        sent = r["status"] is not None or (r["error"] and "HTTPError" not in r["error"])
        if r["status"] is None:
            probe_failed.append("%s: %s" % (r["case"], r["error"]))
        _ = sent
    if args.fail_on_verdict:
        for r in results:
            if not r["verdict"].get("ok"):
                return 1
    if probe_failed:
        print("\n[probe-failed] " + "; ".join(probe_failed))
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
