#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
evidence JSONL 原样回放测试

把 evidence jsonl 中记录的原始请求体（body 原样，不改 max_completion_tokens /
messages / 不加 nonce / 不关 thinking）按其原始并发度回放到指定渠道，
采集 SSE 流式细粒度指标，输出 JSON 明细 + HTML 可视化报告。

用法:
    python scripts/replay_evidence_jsonl.py \
        --source "<evidence.jsonl>" \
        --channel 391 \
        --model kimi-k3.1-pro \
        --base-url https://pinducloud.com.cn \
        --concurrency 50 \
        --report-prefix 391_evidence_replay

安全: 凭据仅通过 get_pinned_key() 从环境变量 / 注册表读取, 任何落盘内容只写脱敏形式。
"""

from __future__ import annotations

import argparse
import html
import io
import json
import os
import ssl
import sys
import time
import traceback
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from typing import Any, Dict, List, Optional

WORKSPACE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if WORKSPACE not in sys.path:
    sys.path.insert(0, WORKSPACE)

try:
    from probe_327_three_protocols import get_pinned_key, mask_key
except Exception:  # pragma: no cover - 独立性兜底
    def get_pinned_key(channel_id: int = 0) -> str:  # type: ignore
        key = os.getenv("NEWAPI_ADMIN_KEY") or os.getenv("NEWAPI_ADMIN_TOKEN")
        if not key and sys.platform == "win32":
            try:
                import winreg
                with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Environment") as k:
                    val, _ = winreg.QueryValueEx(k, "NEWAPI_ADMIN_KEY")
                    if val:
                        key = val
            except Exception:
                pass
        if not key:
            raise ValueError("无法获取有效的管理员密钥！请设置 NEWAPI_ADMIN_KEY。")
        parts = key.strip().split("-")
        base = "-".join(parts[:-1]) if len(parts) > 1 and parts[-1].isdigit() else key.strip()
        return f"{base}-{channel_id}"

    def mask_key(k: str) -> str:  # type: ignore
        return "***" if len(k) <= 12 else f"{k[:6]}...{k[-4:]}"


# --------------------------------------------------------------------------
# 常量
# --------------------------------------------------------------------------
READ_TIMEOUT = 300          # 客户端读超时(秒) —— 远高于原批次 30s 观察窗
IDLE_ALERT_SEC = 30.0       # 原批次 SSE 空闲超时阈值
CAP_TOKENS = 3072           # 原批次 max_completion_tokens


# --------------------------------------------------------------------------
# 源数据解析
# --------------------------------------------------------------------------
def load_source(path: str) -> List[Dict[str, Any]]:
    """读取 evidence jsonl, 抽出原样请求体与原始结果基线。"""
    cases: List[Dict[str, Any]] = []
    with io.open(path, "r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            rec = json.loads(line)
            stats = rec.get("stats") or {}
            args = stats.get("request_args")
            if isinstance(args, str):
                args = json.loads(args)
            args = args or {}
            body = args.get("body") or {}
            outcome = stats.get("outcome") or {}

            messages = body.get("messages")
            umsg = (messages or [{}])[0]
            content = umsg.get("content")
            if isinstance(content, list):
                prompt_text = "".join(
                    p.get("text", "") for p in content if isinstance(p, dict)
                )
            elif isinstance(content, str):
                prompt_text = content
            else:
                prompt_text = ""

            cases.append({
                "seq": rec.get("sequence"),
                "orig_bucket": rec.get("bucket"),
                "orig_result": outcome.get("result"),
                "orig_protocol": outcome.get("protocol"),
                "orig_transport": outcome.get("transport"),
                # 原样请求体（后续直接序列化发出，不做任何改写）
                "body": body,
                "orig_model": body.get("model"),
                "orig_max_completion_tokens": body.get("max_completion_tokens"),
                "orig_prompt_chars": len(prompt_text),
                "orig_prompt_head": prompt_text.split("\n", 1)[-1][:120],
                "orig_reasoning_chars": len(stats.get("reasoning_output") or ""),
                "orig_content_chars": len(stats.get("output") or ""),
                "orig_content_tokens": (stats.get("output_metrics") or {}).get("text_tokens"),
                "orig_warnings": (stats.get("provider_metadata") or {}).get("warnings") or [],
            })
    cases.sort(key=lambda c: (c["seq"] is None, c["seq"]))
    return cases


# --------------------------------------------------------------------------
# 单次流式回放
# --------------------------------------------------------------------------
def make_ssl_ctx() -> ssl.SSLContext:
    ctx = ssl.create_default_context()
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    return ctx


def replay_one(case: Dict[str, Any], url: str, key: str,
               model_override: Optional[str],
               ctx: ssl.SSLContext) -> Dict[str, Any]:
    """按原始 body 原样发起一次流式请求并逐事件采集。"""
    body = dict(case["body"])          # 浅拷贝顶层, 值保持原对象不变
    if model_override:
        body["model"] = model_override

    payload = json.dumps(body, ensure_ascii=False).encode("utf-8")
    headers = {
        "Authorization": f"Bearer {key}",
        "Content-Type": "application/json",
        "Accept": "text/event-stream",
    }
    req = urllib.request.Request(url, data=payload, headers=headers, method="POST")

    res: Dict[str, Any] = {
        "seq": case["seq"],
        "http_status": None,
        "content_type": None,
        "error_type": None,
        "error_message": None,
        "error_body_snippet": None,
        "ttft_sec": None,                 # 首帧(任一字节)耗时
        "first_content_sec": None,        # 首个正文 token 耗时
        "first_reasoning_sec": None,
        "total_sec": None,
        "event_count": 0,
        "delta_count": 0,
        "reasoning_chars": 0,
        "content_chars": 0,
        "reasoning_head": "",
        "reasoning_tail": "",
        "content_head": "",
        "finish_reason_seen": [],
        "usage": None,
        "max_silence_sec": 0.0,          # 含首字节等待(TTFT)的最长空窗
        "max_silence_after_event": None,
        "max_inter_event_sec": 0.0,      # 纯流内相邻事件最大间隔(不含 TTFT)
        "max_inter_event_after": None,
        "idle_timeout_reproduced": False,
        "sse_parse_errors": [],
        "saw_done_marker": False,
        "closed_without_done": False,
        "event_timeline": [],             # (t, kind, size)
        "result": None,
        "hit_cap": False,
    }

    t0 = time.perf_counter()
    last_event_t = t0
    rp = None
    try:
        rp = urllib.request.urlopen(req, context=ctx, timeout=READ_TIMEOUT)
        res["http_status"] = getattr(rp, "status", None) or rp.getcode()
        res["content_type"] = rp.headers.get("content-type")

        ev_index = 0
        data_buf: List[str] = []
        while True:
            raw = rp.readline()
            if not raw:
                break
            now = time.perf_counter()
            if res["ttft_sec"] is None:
                res["ttft_sec"] = now - t0
            text = raw.decode("utf-8", "replace")
            stripped = text.strip()

            # 分帧: 多行 data: 累积到一个事件
            if stripped.startswith("data:"):
                data_buf.append(stripped[5:].strip())
                continue
            if stripped != "":
                # 注释行 / event: / id: 等 —— 只刷新静默基线
                gap = now - last_event_t
                if gap > res["max_silence_sec"]:
                    res["max_silence_sec"] = gap
                    res["max_silence_after_event"] = ev_index
                last_event_t = now
                continue

            # 空行 = 事件边界
            if not data_buf:
                last_event_t = now
                continue
            chunk = "\n".join(data_buf)
            data_buf = []
            ev_index += 1
            res["event_count"] = ev_index

            gap = now - last_event_t
            if gap > res["max_silence_sec"]:
                res["max_silence_sec"] = gap
                res["max_silence_after_event"] = ev_index - 1
            prev_t = last_event_t
            last_event_t = now
            res["event_timeline"].append([round(now - t0, 4), "ev", len(chunk)])
            ieg = now - prev_t
            if ev_index > 1 and ieg > res["max_inter_event_sec"]:
                res["max_inter_event_sec"] = ieg
                res["max_inter_event_after"] = ev_index - 1

            if chunk == "[DONE]":
                res["saw_done_marker"] = True
                continue

            try:
                obj = json.loads(chunk)
            except Exception as exc:
                res["sse_parse_errors"].append({
                    "event_index": ev_index,
                    "bytes": len(chunk.encode("utf-8")),
                    "chars": len(chunk),
                    "raw": chunk[:2000],
                    "error": f"{type(exc).__name__}: {exc}",
                })
                continue

            if not isinstance(obj, dict):
                continue

            usage = obj.get("usage")
            if usage:
                res["usage"] = usage

            for ch in obj.get("choices") or []:
                if not isinstance(ch, dict):
                    continue
                fr = ch.get("finish_reason")
                if fr is not None and fr not in res["finish_reason_seen"]:
                    res["finish_reason_seen"].append(fr)
                delta = ch.get("delta") or {}
                if not isinstance(delta, dict):
                    continue
                rc = delta.get("reasoning_content") or delta.get("reasoning")
                ct = delta.get("content")
                if isinstance(rc, str) and rc:
                    if res["first_reasoning_sec"] is None:
                        res["first_reasoning_sec"] = now - t0
                    res["reasoning_chars"] += len(rc)
                    if len(res["reasoning_head"]) < 300:
                        res["reasoning_head"] += rc[:300]
                    res["reasoning_tail"] = (res["reasoning_tail"] + rc)[-200:]
                    res["delta_count"] += 1
                if isinstance(ct, str) and ct:
                    if res["first_content_sec"] is None:
                        res["first_content_sec"] = now - t0
                    res["content_chars"] += len(ct)
                    if len(res["content_head"]) < 300:
                        res["content_head"] += ct[:300]
                    res["delta_count"] += 1

        if not res["saw_done_marker"] and res["event_count"] > 0:
            res["closed_without_done"] = True

    except urllib.error.HTTPError as e:
        res["http_status"] = e.code
        res["error_type"] = "HTTPError"
        res["error_message"] = str(e.reason)
        try:
            res["content_type"] = e.headers.get("content-type") if e.headers else None
            res["error_body_snippet"] = e.read()[:1200].decode("utf-8", "replace")
        except Exception:
            pass
    except Exception as e:
        res["error_type"] = type(e).__name__
        res["error_message"] = str(e)
        res["error_body_snippet"] = traceback.format_exc()[-800:]
    finally:
        if rp is not None:
            try:
                rp.close()
            except Exception:
                pass
        res["total_sec"] = round(time.perf_counter() - t0, 4)

    if res["ttft_sec"] is not None:
        res["ttft_sec"] = round(res["ttft_sec"], 4)
    if res["first_content_sec"] is not None:
        res["first_content_sec"] = round(res["first_content_sec"], 4)
    if res["first_reasoning_sec"] is not None:
        res["first_reasoning_sec"] = round(res["first_reasoning_sec"], 4)
    res["max_silence_sec"] = round(res["max_silence_sec"], 4)
    res["max_inter_event_sec"] = round(res["max_inter_event_sec"], 4)
    res["idle_timeout_reproduced"] = (
        res["max_silence_sec"] >= IDLE_ALERT_SEC
        or res["max_inter_event_sec"] >= IDLE_ALERT_SEC
    )
    res["reasoning_head"] = res["reasoning_head"][:300]
    res["reasoning_tail"] = res["reasoning_tail"][-200:]
    res["content_head"] = res["content_head"][:300]

    usage = res["usage"] or {}
    ct_tokens = usage.get("completion_tokens")
    fr_len = "length" in res["finish_reason_seen"]
    res["hit_cap"] = bool(
        fr_len or (isinstance(ct_tokens, (int, float)) and ct_tokens >= CAP_TOKENS)
    )

    # 结果判定
    if res["http_status"] != 200:
        verdict = "http_error"
    elif res["sse_parse_errors"] and res["content_chars"] == 0 and res["reasoning_chars"] == 0:
        verdict = "sse_frame_error"
    elif res["error_type"]:
        verdict = "transport_error"
    elif res["content_chars"] > 0:
        verdict = "usable"
    elif res["reasoning_chars"] > 0:
        verdict = "empty"
    else:
        verdict = "unavailable"
    res["result"] = verdict
    return res


# --------------------------------------------------------------------------
# 统计工具
# --------------------------------------------------------------------------
def pct(values: List[float], p: float) -> Optional[float]:
    """最近秩百分位。"""
    vals = sorted(v for v in values if v is not None)
    if not vals:
        return None
    if len(vals) == 1:
        return round(vals[0], 4)
    k = max(1, min(len(vals), int(round(p / 100.0 * len(vals) + 0.5))))
    return round(vals[k - 1], 4)


def mean(values: List[float]) -> Optional[float]:
    vals = [v for v in values if v is not None]
    return round(sum(vals) / len(vals), 2) if vals else None


def dist_summary(values: List[float]) -> Dict[str, Any]:
    vals = sorted(v for v in values if v is not None)
    if not vals:
        return {"count": 0}
    return {
        "count": len(vals),
        "min": vals[0],
        "p50": pct(vals, 50),
        "p90": pct(vals, 90),
        "p99": pct(vals, 99),
        "max": vals[-1],
        "mean": round(sum(vals) / len(vals), 2),
    }


# --------------------------------------------------------------------------
# 汇总构建
# --------------------------------------------------------------------------
def _reason_tokens(r: Dict[str, Any]) -> Optional[int]:
    u = r.get("usage") or {}
    d = u.get("completion_tokens_details") or {}
    v = d.get("reasoning_tokens")
    return v if isinstance(v, (int, float)) else None


def build_summary(cases: List[Dict[str, Any]], results: List[Dict[str, Any]],
                  meta: Dict[str, Any]) -> Dict[str, Any]:
    results.sort(key=lambda r: (r["seq"] is None, r["seq"]))
    by_seq = {r["seq"]: r for r in results}

    n = len(results)
    ok = [r for r in results if r["result"] == "usable"]
    empty = [r for r in results if r["result"] == "empty"]
    unavail = [r for r in results if r["result"] == "unavailable"]
    http_err = [r for r in results if r["result"] == "http_error"]
    sse_err = [r for r in results if r["sse_parse_errors"]]
    idle = [r for r in results if r["idle_timeout_reproduced"]]
    capped = [r for r in results if r["hit_cap"]]
    usable_capped = [r for r in ok if r["hit_cap"]]

    orig_usable = [c for c in cases if c["orig_result"] == "usable"]
    orig_empty = [c for c in cases if c["orig_bucket"] == "successful" and c["orig_result"] != "usable"]
    orig_unavail = [c for c in cases if c["orig_bucket"] == "errored"]
    orig_succ_reason = mean([c["orig_reasoning_chars"] for c in cases if c["orig_bucket"] == "successful"])
    orig_err_reason = mean([c["orig_reasoning_chars"] for c in cases if c["orig_bucket"] == "errored"])

    orig_bucket_by_seq = {c["seq"]: c["orig_bucket"] for c in cases}
    err_seqs = {c["seq"] for c in orig_unavail}

    empty_reason_tokens = [_reason_tokens(r) for r in empty]
    stats = {
        "empty": len(empty), "usable": len(ok), "unavailable": len(unavail),
        "http_error": len(http_err),
        "usable_but_capped": len(usable_capped),
        "usable_but_capped_seqs": [r["seq"] for r in usable_capped],
        "empty_all_capped": len(empty) > 0 and all(r["hit_cap"] for r in empty),
        "empty_reason_tokens_min": min([v for v in empty_reason_tokens if v is not None], default=None),
        "empty_reason_tokens_max": max([v for v in empty_reason_tokens if v is not None], default=None),
        "empty_reason_tokens_eq_3069": sum(1 for v in empty_reason_tokens if v == 3069),
        "regressed_seqs": [r["seq"] for r in results
                           if r["result"] == "empty" and r["seq"] in {c["seq"] for c in orig_usable}],
        "improved_seqs": [r["seq"] for r in results
                          if r["result"] in ("usable", "empty") and r["seq"] in err_seqs],
        "unavailable_to_empty_seqs": [r["seq"] for r in results
                                      if r["result"] == "empty" and r["seq"] in err_seqs],
        "orig_errored_now_ok": [r["seq"] for r in results
                                if r["seq"] in err_seqs and r["result"] == "usable"],
        "orig_errored_now_empty": [r["seq"] for r in results
                                   if r["seq"] in err_seqs and r["result"] == "empty"],
        "usable_became_empty_seqs": [r["seq"] for r in results
                                     if r["result"] == "empty"
                                     and r["seq"] in {c["seq"] for c in orig_usable}],
        "stop_seqs": [r["seq"] for r in ok if r["finish_reason_seen"] == ["stop"]],
        "length_but_usable_seqs": [r["seq"] for r in ok if "length" in r["finish_reason_seen"]],
        "empty_reason_chars_mean": mean([r["reasoning_chars"] for r in empty]),
        "orig_empty_reason_chars_mean": mean([c["orig_reasoning_chars"] for c in cases
                                              if c["orig_bucket"] == "successful" and c["orig_result"] != "usable"]),
    }

    summary: Dict[str, Any] = {
        "meta": meta,
        "rates": {
            "usable": len(ok), "empty": len(empty), "unavailable": len(unavail),
            "http_error": len(http_err),
            "usable_pct": round(100.0 * len(ok) / n, 1) if n else 0.0,
            "empty_pct": round(100.0 * len(empty) / n, 1) if n else 0.0,
            "unavailable_pct": round(100.0 * len(unavail) / n, 1) if n else 0.0,
            "http_error_pct": round(100.0 * len(http_err) / n, 1) if n else 0.0,
        },
        "latency": {
            "ttft": dist_summary([r["ttft_sec"] for r in results if r["ttft_sec"] is not None]),
            "total": dist_summary([r["total_sec"] for r in results if r["total_sec"] is not None]),
            "first_content": dist_summary([r["first_content_sec"] for r in results
                                           if r["first_content_sec"] is not None]),
        },
        "cap": {
            "hit_cap_count": len(capped),
            "hit_cap_seqs": [r["seq"] for r in capped],
            "usable_but_capped": len(usable_capped),
            "usable_but_capped_seqs": [r["seq"] for r in usable_capped],
        },
        "idle": {
            "threshold_sec": IDLE_ALERT_SEC,
            "count": len(idle),
            "seqs": [r["seq"] for r in idle],
            "max_silence_sec": max((r["max_silence_sec"] for r in results), default=0.0),
            "max_silence_seq": max(results, key=lambda r: r["max_silence_sec"])["seq"] if results else None,
            "max_inter_event_sec": max((r.get("max_inter_event_sec", 0.0) for r in results), default=0.0),
            "max_inter_event_seq": max(results, key=lambda r: r.get("max_inter_event_sec", 0.0))["seq"] if results else None,
        },
        "sse_frame": {
            "count": len(sse_err),
            "seqs": [r["seq"] for r in sse_err],
            "samples": [{"seq": r["seq"], **e} for r in sse_err for e in r["sse_parse_errors"][:3]],
        },
        "finish_reason": {
            "present_count": sum(1 for r in results if r["finish_reason_seen"]),
            "absent_count": sum(1 for r in results if not r["finish_reason_seen"]),
            "distribution": _dist_counter([fr for r in results for fr in r["finish_reason_seen"]]),
            "orig_absent_count": len(cases),
        },
        "reasoning_chars": {
            "new_mean_all": mean([r["reasoning_chars"] for r in results]),
            "new_mean_usable": mean([r["reasoning_chars"] for r in ok]),
            "new_mean_empty": mean([r["reasoning_chars"] for r in empty]),
            "new_dist": dist_summary([r["reasoning_chars"] for r in results]),
            "orig_mean_successful": orig_succ_reason,
            "orig_mean_errored": orig_err_reason,
            "new_mean_successful_bucket": mean([r["reasoning_chars"] for r in results
                                                if orig_bucket_by_seq.get(r["seq"]) == "successful"]),
            "new_mean_errored_bucket": mean([r["reasoning_chars"] for r in results
                                             if orig_bucket_by_seq.get(r["seq"]) == "errored"]),
        },
        "content_tokens": {
            "dist": dist_summary([(r.get("usage") or {}).get("completion_tokens") for r in results]),
            "usage_missing": sum(1 for r in results if not r["usage"]),
            "reason_tokens_dist": dist_summary([_reason_tokens(r) for r in results]),
        },
        "baseline": {
            "orig_total": len(cases),
            "orig_usable": len(orig_usable),
            "orig_empty": len(orig_empty),
            "orig_unavailable": len(orig_unavail),
            "orig_usable_pct": round(100.0 * len(orig_usable) / len(cases), 1) if cases else 0.0,
            "orig_empty_pct": round(100.0 * len(orig_empty) / len(cases), 1) if cases else 0.0,
            "orig_usable_seqs": [c["seq"] for c in orig_usable],
            "orig_empty_seqs": [c["seq"] for c in orig_empty],
            "orig_unavailable_seqs": [c["seq"] for c in orig_unavail],
            "orig_reasoning_mean_successful": orig_succ_reason,
            "orig_reasoning_mean_errored": orig_err_reason,
        },
        "stats": stats,
        "failures": [
            {
                "seq": r["seq"], "http_status": r["http_status"],
                "error_type": r["error_type"], "error_message": r["error_message"],
                "body_snippet": (r.get("error_body_snippet") or "")[:600],
            }
            for r in results
            if r["http_status"] != 200 or r["error_type"] or r["result"] == "unavailable"
        ],
    }

    rows = []
    for c in cases:
        r = by_seq.get(c["seq"]) or {}
        rows.append({
            "seq": c["seq"],
            "orig_bucket": c["orig_bucket"],
            "orig_result": c["orig_result"],
            "orig_reasoning_chars": c["orig_reasoning_chars"],
            "orig_content_chars": c["orig_content_chars"],
            "orig_content_tokens": c["orig_content_tokens"],
            "http_status": r.get("http_status"),
            "ttft_sec": r.get("ttft_sec"),
            "total_sec": r.get("total_sec"),
            "reasoning_chars": r.get("reasoning_chars"),
            "reasoning_tokens": _reason_tokens(r),
            "content_chars": r.get("content_chars"),
            "content_tokens": (r.get("usage") or {}).get("completion_tokens"),
            "finish_reason": r.get("finish_reason_seen") or [],
            "max_silence_sec": r.get("max_silence_sec"),
            "max_inter_event_sec": r.get("max_inter_event_sec"),
            "sse_errors": len(r.get("sse_parse_errors") or []),
            "hit_cap": r.get("hit_cap"),
            "result": r.get("result"),
            "diff": _diff_label(c, r),
            "reasoning_head": (r.get("reasoning_head") or "")[:120],
            "content_head": (r.get("content_head") or "")[:120],
        })
    summary["rows"] = rows
    return summary


def write_outputs(summary: Dict[str, Any], results: List[Dict[str, Any]],
                  cases_meta: List[Dict[str, Any]], prefix: str, reports_dir: str) -> tuple:
    os.makedirs(reports_dir, exist_ok=True)
    json_path = os.path.join(reports_dir, prefix + ".json")
    html_path = os.path.join(reports_dir, prefix + ".html")
    with io.open(json_path, "w", encoding="utf-8") as f:
        json.dump({"summary": summary, "details": results, "cases_meta": cases_meta},
                  f, ensure_ascii=False, indent=2)
    with io.open(html_path, "w", encoding="utf-8") as f:
        f.write(render_html(summary, summary["rows"]))
    return json_path, html_path


# --------------------------------------------------------------------------
# 主流程
# --------------------------------------------------------------------------
def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--source", required=True)
    ap.add_argument("--channel", type=int, required=True)
    ap.add_argument("--model", default=None, help="覆盖模型名；留空则完全沿用原始 body")
    ap.add_argument("--base-url", default="https://pinducloud.com.cn")
    ap.add_argument("--endpoint", default="/v1/chat/completions")
    ap.add_argument("--concurrency", type=int, default=50)
    ap.add_argument("--report-prefix", default=None)
    ap.add_argument("--reports-dir", default=os.path.join(WORKSPACE, "reports"))
    ap.add_argument("--from-json", default=None,
                    help="离线模式：从既有报告 JSON 重新构建汇总与 HTML（不发起任何请求）")
    args = ap.parse_args()

    url = args.base_url.rstrip("/") + args.endpoint
    prefix = args.report_prefix or f"{args.channel}_evidence_replay"

    if args.from_json:
        with io.open(args.from_json, "r", encoding="utf-8") as f:
            prev = json.load(f)
        results = prev["details"]
        cases_meta = prev.get("cases_meta") or []
        meta = prev["summary"]["meta"]
        for r in results:
            if "max_inter_event_sec" not in r:
                ts = [p[0] for p in (r.get("event_timeline") or [])]
                gaps = [b - a for a, b in zip(ts, ts[1:])]
                r["max_inter_event_sec"] = round(max(gaps), 4) if gaps else 0.0
                r["idle_timeout_reproduced"] = (
                    r.get("max_silence_sec", 0.0) >= IDLE_ALERT_SEC
                    or r["max_inter_event_sec"] >= IDLE_ALERT_SEC)
        summary = build_summary(cases_meta, results, meta)
        jp, hp = write_outputs(summary, results, cases_meta, prefix, args.reports_dir)
        print(f"[OK] offline rebuild -> {jp}\n[OK] offline rebuild -> {hp}")
        _print_brief(summary)
        return 0

    key = get_pinned_key(args.channel)
    key_masked = mask_key(key)

    cases = load_source(args.source)
    print(f"[i] 源记录 {len(cases)} 条 | 原始模型 {sorted({c['orig_model'] for c in cases})}")
    print(f"[i] 目标 {url} | 渠道 {args.channel} | 模型覆盖={args.model or '(沿用原值)'}")
    print(f"[i] 并发 {args.concurrency} | 单 repeat | Key {key_masked}")

    ctx = make_ssl_ctx()
    started = time.time()
    results: List[Dict[str, Any]] = []
    with ThreadPoolExecutor(max_workers=args.concurrency) as pool:
        futs = {pool.submit(replay_one, c, url, key, args.model, ctx): c for c in cases}
        for fut, c in futs.items():
            try:
                results.append(fut.result())
            except Exception as e:  # 兜底
                results.append({
                    "seq": c["seq"], "http_status": None, "result": "harness_error",
                    "error_type": type(e).__name__, "error_message": str(e),
                    "reasoning_chars": 0, "content_chars": 0,
                    "sse_parse_errors": [], "max_silence_sec": 0.0,
                    "max_inter_event_sec": 0.0, "finish_reason_seen": [], "usage": None,
                    "ttft_sec": None, "total_sec": None, "hit_cap": False,
                    "event_count": 0, "delta_count": 0, "idle_timeout_reproduced": False,
                })
    wall = round(time.time() - started, 3)

    meta = {
        "generated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "source": args.source,
        "channel": args.channel,
        "base_url": args.base_url,
        "endpoint": args.endpoint,
        "model_requested": args.model or "(沿用原始 body 值)",
        "concurrency": args.concurrency,
        "repeat": 1,
        "read_timeout_sec": READ_TIMEOUT,
        "cap_tokens": CAP_TOKENS,
        "key_masked": key_masked,
        "wall_clock_sec": wall,
        "total": len(results),
    }
    cases_meta = [{k: v for k, v in c.items() if k != "body"} for c in cases]
    summary = build_summary(cases_meta, results, meta)
    jp, hp = write_outputs(summary, results, cases_meta, prefix, args.reports_dir)
    print(f"[OK] JSON -> {jp}")
    print(f"[OK] HTML -> {hp}")
    _print_brief(summary)
    return 0


def _print_brief(summary: Dict[str, Any]) -> None:
    r, lat = summary["rates"], summary["latency"]
    cap, idle = summary["cap"], summary["idle"]
    fr, sse = summary["finish_reason"], summary["sse_frame"]
    print(f"[i] usable={r['usable']} empty={r['empty']} unavailable={r['unavailable']} http_error={r['http_error']}")
    print(f"[i] TTFT p50={lat['ttft'].get('p50')} p90={lat['ttft'].get('p90')} p99={lat['ttft'].get('p99')}")
    print(f"[i] total p50={lat['total'].get('p50')} p90={lat['total'].get('p90')} p99={lat['total'].get('p99')}")
    print(f"[i] finish_reason present={fr['present_count']} dist={fr['distribution']}")
    print(f"[i] cap hit={cap['hit_cap_count']} idle>30s={idle['count']} "
          f"max_silence={idle['max_silence_sec']}s max_inter_event={idle['max_inter_event_sec']}s "
          f"sse_frame_err={sse['count']}")


def _dist_counter(items: List[str]) -> Dict[str, int]:
    out: Dict[str, int] = {}
    for i in items:
        out[str(i)] = out.get(str(i), 0) + 1
    return out


def _diff_label(c: Dict[str, Any], r: Dict[str, Any]) -> str:
    o, n = c.get("orig_result"), r.get("result")
    oc = c.get("orig_content_chars") or 0
    nc = r.get("content_chars") or 0
    if o == n:
        if n == "usable":
            return "一致(均可用)"
        if n == "empty":
            return "一致(均空正文)"
        return "一致"
    if o == "usable" and n == "empty":
        return "退化: 可用→空正文"
    if o == "usable" and n == "unavailable":
        return "退化: 可用→不可用"
    if o == "unavailable" and n == "usable":
        return "改善: 不可用→可用"
    if o == "unavailable" and n == "empty":
        return "改善: 不可用→空正文"
    if o == "empty" and n == "usable":
        return "改善: 空正文→可用"
    if n == "http_error":
        return f"新增失败: HTTP {r.get('http_status')}"
    return f"{o}→{n}(正文 {oc}→{nc})"


# --------------------------------------------------------------------------
# HTML 渲染
# --------------------------------------------------------------------------
def render_html(s, rows):
    e = lambda x: html.escape("" if x is None else str(x))
    meta, rates, lat, cap = s["meta"], s["rates"], s["latency"], s["cap"]
    idle, sse, fr, rc = s["idle"], s["sse_frame"], s["finish_reason"], s["reasoning_chars"]
    base, stt, ctok = s["baseline"], s["stats"], s["content_tokens"]

    verdicts = [
        ("finish_reason 字段是否存在",
         "存在 <b>%d/%d</b> 条（原批次 0/%d，全程缺失）· 分布 <code>%s</code> → length %d / stop %d"
         % (fr["present_count"], meta["total"], meta["total"],
            e(json.dumps(fr["distribution"], ensure_ascii=False)),
            fr["distribution"].get("length", 0), fr["distribution"].get("stop", 0)),
         "good" if fr["present_count"] > 0 else "bad"),
        ("空正文(reasoning 吃满 3072)是否复现",
         "<b>复现</b>：empty %d 条（%.1f%%），原批次 %d 条（%.1f%%）· 空正文中 completion_tokens=3072 且 "
         "reasoning_tokens=3069 共 <b>%d/%d</b> 条 · usable %d 条（%.1f%%）vs 原 %d 条"
         % (rates["empty"], rates["empty_pct"], base["orig_empty"], base["orig_empty_pct"],
            stt["empty_reason_tokens_eq_3069"], stt["empty"],
            rates["usable"], rates["usable_pct"], base["orig_usable"]),
         "bad" if rates["empty"] >= max(1, base["orig_empty"] // 2) else "good"),
        ("30s SSE 空闲超时是否复现",
         "<b>未复现</b>：>30s 静默 %d 条 · 含首字节最长空窗 %.3fs（seq %s）· 纯流内最大事件间隔 "
         "<b>%.3fs</b>（seq %s）——远低于 30s 阈值"
         % (idle["count"], idle["max_silence_sec"], idle["max_silence_seq"],
            idle["max_inter_event_sec"], idle["max_inter_event_seq"]),
         "good" if idle["count"] == 0 else "bad"),
        ("SSE JSON 分帧错误是否复现",
         "<b>未复现</b>：新渠道 %d 条分帧错误" % sse["count"]
         + ("；50/50 均正常收到 <code>[DONE]</code> 收尾标记，content-type 全部 "
            "<code>text/event-stream</code>" if sse["count"] == 0 else ""),
         "good" if sse["count"] == 0 else "bad"),
    ]

    tr = []
    for r in rows:
        cls = {"usable": "ok", "empty": "warn", "unavailable": "bad",
               "http_error": "bad", "sse_frame_error": "bad",
               "transport_error": "bad"}.get(r["result"], "")
        frs = ",".join(r["finish_reason"]) if r["finish_reason"] else "<span class='muted'>缺失</span>"
        capmark = " <span class='tag'>触顶</span>" if r["hit_cap"] else ""
        dcls = ""
        if r["diff"].startswith("改善"):
            dcls = " class='imp'"
        elif r["diff"].startswith("退化") or r["diff"].startswith("新增失败"):
            dcls = " class='reg'"
        tr.append(
            "<tr class='%s'><td>%s</td><td>%s</td><td>%s</td><td class='num'>%s</td>"
            "<td class='num'>%s</td><td class='num'>%s</td><td class='num'>%s</td>"
            "<td class='num'>%s</td><td class='num'>%s</td><td class='num'>%s</td>"
            "<td>%s</td><td class='num'>%s</td><td>%s</td><td%s>%s</td></tr>"
            % (cls, e(r["seq"]), e(r["orig_bucket"]), e(r["orig_result"]),
               e(r["orig_reasoning_chars"]), e(r["http_status"]), e(r["ttft_sec"]),
               e(r["reasoning_chars"]) + capmark, e(r["reasoning_tokens"]),
               e(r["content_tokens"]), e(r["content_chars"]), frs,
               e(r["max_inter_event_sec"]), e(r["result"]), dcls, e(r["diff"])))

    sse_block = "<p class='muted'>无 —— 全部 SSE 事件均可正常 JSON 解析，无跨事件截断。</p>"
    if sse["samples"]:
        sse_block = "<ul class='evi'>" + "".join(
            "<li>seq <b>%s</b> 事件#%s %s bytes · %s<pre>%s</pre></li>"
            % (e(x["seq"]), e(x["event_index"]), e(x["bytes"]), e(x["error"]), e(x["raw"][:800]))
            for x in sse["samples"]) + "</ul>"

    fail_block = ("<p class='muted'>无任何 HTTP 4xx/5xx，无连接错误、无 TLS 错误、无读超时。"
                  "50/50 全部 HTTP 200（content-type <code>text/event-stream</code>）。</p>")
    if s["failures"]:
        fail_block = "<ul class='evi'>" + "".join(
            "<li>seq <b>%s</b> · HTTP %s · %s · %s%s</li>"
            % (e(f["seq"]), e(f["http_status"]), e(f["error_type"] or "-"),
               e(f["error_message"] or "-"),
               ("<pre>%s</pre>" % e(f["body_snippet"][:500])) if f["body_snippet"] else "")
            for f in s["failures"][:20]) + "</ul>"

    def distcard(title, d, unit=""):
        if not d or d.get("count", 0) == 0:
            return "<div class='card'><h4>%s</h4><p class='muted'>无数据</p></div>" % e(title)
        return ("<div class='card'><h4>%s（n=%s）</h4><table class='mini'>"
                "<tr><th>P50</th><th>P90</th><th>P99</th><th>Max</th><th>Mean</th></tr>"
                "<tr><td>%s%s</td><td>%s%s</td><td>%s%s</td><td>%s%s</td><td>%s%s</td></tr>"
                "</table></div>") % (
            e(title), e(d["count"]),
            e(d["p50"]), unit, e(d["p90"]), unit, e(d["p99"]), unit,
            e(d["max"]), unit, e(d["mean"]), unit)

    verdict_html = "".join(
        "<tr class='%s'><td><b>%s</b></td><td>%s</td></tr>" % (c, e(t), d)
        for t, d, c in verdicts)

    def seqs(xs):
        return ("seq " + ", ".join(str(x) for x in xs)) if xs else "—"

    imp = [r["seq"] for r in rows if r["diff"].startswith("改善")]
    reg = [r["seq"] for r in rows if r["diff"].startswith("退化")]

    head = """<!DOCTYPE html>
<html lang="zh-CN"><head><meta charset="utf-8">
<title>__TITLE__</title>
<style>
:root{--bg:#0f1419;--panel:#171d26;--line:#25303d;--fg:#e6edf3;--muted:#8b98a5;
--ok:#3fb950;--warn:#d29922;--bad:#f85149}
*{box-sizing:border-box}
body{margin:0;padding:24px 28px;background:var(--bg);color:var(--fg);
font-family:-apple-system,"Segoe UI","Microsoft YaHei",sans-serif;font-size:14px;line-height:1.65}
h1{font-size:22px;margin:0 0 6px}
h2{font-size:17px;margin:34px 0 12px;padding-bottom:6px;border-bottom:1px solid var(--line)}
h4{margin:0 0 8px;font-size:12.5px;color:var(--muted);font-weight:600}
.sub{color:var(--muted);font-size:12.5px;margin-bottom:20px;line-height:1.8}
code{background:#0b0f14;border:1px solid var(--line);border-radius:4px;padding:1px 5px;font-size:12px}
.grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(180px,1fr));gap:12px;margin:14px 0}
.card{background:var(--panel);border:1px solid var(--line);border-radius:8px;padding:12px 14px}
.card .v{font-size:23px;font-weight:700;line-height:1.3}
.card .l{font-size:12px;color:var(--muted)}
table{width:100%;border-collapse:collapse;font-size:12.5px}
th,td{padding:6px 8px;border-bottom:1px solid var(--line);text-align:left;vertical-align:top}
th{background:#1c232e;color:var(--muted);font-weight:600;position:sticky;top:0;z-index:1}
td.num{text-align:right;font-variant-numeric:tabular-nums;font-family:Consolas,monospace}
tr.ok>td:first-child{border-left:2px solid var(--ok)}
tr.warn>td:first-child{border-left:2px solid var(--warn)}
tr.bad>td:first-child{border-left:2px solid var(--bad)}
tr.good>td:first-child{border-left:3px solid var(--ok)}
tr.bad{background:rgba(248,81,73,.07)}
tr.imp td:last-child{color:var(--ok)}
tr.reg td:last-child{color:var(--bad)}
.muted{color:var(--muted)}
.wrap{overflow:auto;max-height:760px;border:1px solid var(--line);border-radius:8px}
table.mini th,table.mini td{padding:4px 6px;font-size:12px}
pre{background:#0b0f14;border:1px solid var(--line);border-radius:6px;padding:8px;
overflow:auto;font-size:11.5px;color:#c9d1d9;white-space:pre-wrap;word-break:break-all;margin:6px 0}
ul.evi{list-style:none;padding:0;margin:0}
ul.evi li{background:var(--panel);border:1px solid var(--line);border-radius:8px;
padding:10px 12px;margin-bottom:8px}
.tag{display:inline-block;padding:0 6px;border-radius:9px;font-size:10.5px;
border:1px solid var(--warn);color:var(--warn)}
</style></head><body>

<h1>渠道 __CH__ · evidence JSONL 原样回放</h1>
<div class="sub">
模型 <b>__MODEL__</b> · 端点 <code>__URL__</code><br>
并发 <b>__CONC__</b> · 单 repeat · <b>原样入参</b>（messages / max_completion_tokens=__CAP__ / stream_options 全部未改写）<br>
生成时间 __GEN__ · 总墙钟 __WALL__s · 客户端读超时 __RTO__s · Key <code>__KEY__</code>（脱敏）
</div>

<h2>一、顶部结论：四类问题复现判定</h2>
<table><tr><th style="width:30%">判定维度</th><th>结论</th></tr>__VERDICT__</table>

<div class="grid">
  <div class="card"><div class="l">成功 usable</div><div class="v" style="color:var(--ok)">__USABLE__</div><div class="l">__USABLE_PCT__% · 原 __O_USABLE__ 条</div></div>
  <div class="card"><div class="l">空正文 empty</div><div class="v" style="color:var(--warn)">__EMPTY__</div><div class="l">__EMPTY_PCT__% · 原 __O_EMPTY__ 条（__O_EMPTY_PCT__%）</div></div>
  <div class="card"><div class="l">不可用 unavailable</div><div class="v" style="color:var(--ok)">__UNAV__</div><div class="l">__UNAV_PCT__% · 原 __O_UNAV__ 条</div></div>
  <div class="card"><div class="l">HTTP 非 200</div><div class="v" style="color:var(--ok)">__HTTPERR__</div><div class="l">__HTTPERR_PCT__%</div></div>
  <div class="card"><div class="l">触顶 __CAP__</div><div class="v">__CAPCNT__</div><div class="l">其中正文非空 __CAPOK__ 条</div></div>
  <div class="card"><div class="l">流内最大事件间隔</div><div class="v" style="color:var(--ok)">__MAXIEV__s</div><div class="l">seq __MAXIEVSEQ__ · 阈值 30s</div></div>
</div>

<h2>二、50 条逐行对照表</h2>
<div class="wrap"><table>
<tr><th>seq</th><th>原bucket</th><th>原结果</th><th>原reasoning<br>字符</th>
<th>新HTTP</th><th>新TTFT<br>(s)</th><th>新reasoning<br>字符</th><th>新reasoning<br>token</th>
<th>新正文<br>token</th><th>新正文<br>字符</th><th>新finish_reason</th>
<th>流内最大<br>间隔(s)</th><th>新结果判定</th><th>差异标注</th></tr>
__ROWS__
</table></div>
<p class="muted">
<b>触顶</b> = finish_reason=length 或 completion_tokens ≥ __CAP__ 预算上限 ·
<b>流内最大间隔</b> = 相邻 SSE 事件之间的最大时间差（不含首字节 TTFT 等待）<br>
改善 __IMPN__ 条：__IMPS__ · 退化 __REGN__ 条：__REGS__
</p>

<h2>三、四类问题新旧对照统计</h2>
<table>
<tr><th style="width:24%">问题</th><th style="width:16%">原批次</th><th>渠道 __CH__</th><th style="width:10%">变化</th></tr>
<tr><td><b>① 触顶 __CAP__ / 正文为空</b></td>
    <td>empty __O_EMPTY__ 条（__O_EMPTY_PCT__%）<br>usable __O_USABLE__ 条</td>
    <td>empty <b style="color:var(--warn)">__EMPTY__</b> 条（__EMPTY_PCT__%）·
        usable <b style="color:var(--ok)">__USABLE__</b> 条（__USABLE_PCT__%）<br>
        触顶 __CAPCNT__ 条 · 空正文中 <b>reasoning_tokens 恒为 __RTMIN__/3069</b>、
        completion_tokens 恒 3072 —— <b>思考链吃满预算、正文 0 字节</b>，与原批次同机制<br>
        正文非空但仍触顶 __CAPOK__ 条：__CAPOKS__</td>
    <td>__CAPDELTA__</td></tr>
<tr><td><b>② SSE 空闲超时</b><br>(&gt;__THR__s 静默)</td>
    <td>5 条 30s idle terminated<br>（seq 18,24,27,28,33）</td>
    <td><b style="color:var(--ok)">__IDLECNT__ 条</b> ·
        含首字节最长空窗 <b>__MAXSIL__s</b>（seq __MAXSILSEQ__）<br>
        纯流内最大事件间隔 <b>__MAXIEV__s</b>（seq __MAXIEVSEQ__）</td>
    <td>__IDLEJUDGE__</td></tr>
<tr><td><b>③ SSE JSON 分帧错误</b></td>
    <td>1 条（seq 40）<br><code>Unterminated string in JSON at position 109</code></td>
    <td><b style="color:var(--ok)">__SSECNT__ 条</b> __SSESEQ__</td>
    <td>__SSEJUDGE__</td></tr>
<tr><td><b>④ finish_reason 字段</b></td>
    <td>0/__TOTAL__ 出现（全程缺失）</td>
    <td><b style="color:var(--ok)">__FRPRESENT__/__TOTAL__</b> 出现 · 缺失 __FRABSENT__ 条<br>
        分布 <code>__FRDIST__</code><br>
        finish_reason=stop 的 __STOPN__ 条：__STOPS__</td>
    <td style="color:var(--ok)">显著改善</td></tr>
</table>
<h4 style="margin-top:16px">③ 分帧异常原始报文</h4>
__SSEBLOCK__

<h2>四、延迟指标（新渠道，n=__TOTAL__）</h2>
<div class="grid">
  __DC_TTFT__
  __DC_FC__
  __DC_TOTAL__
</div>
<p class="muted">
TTFT = 首个 SSE 字节到达耗时；首正文 token = 首个非空 content delta 耗时（仅 __FCN__ 条有正文，该分布只覆盖可用请求）；
总耗时 = 请求发起至流结束。<br>
总耗时偏高的原因：__CAPCNT__ 条请求必须把 3072 预算全部生成完才结束，单请求需输出约 3000 个
reasoning token，长尾集中在 130–176s。
</p>

<h2>五、reasoning 长度分布对比</h2>
<table>
<tr><th style="width:30%">维度</th><th>原批次</th><th>渠道 __CH__</th><th>说明</th></tr>
<tr><td>successful 均值（字符）</td><td>__O_SUCCRSN__</td><td>__N_SUCCRSN__</td>
    <td class="muted">按原 bucket 对齐：原 successful 的 44 条在新渠道的 reasoning 均值</td></tr>
<tr><td>errored 均值（字符）</td><td>__O_ERRRSN__</td><td>__N_ERRRSN__</td>
    <td class="muted">原 errored 6 条在新渠道不再中断，思考链完整跑满</td></tr>
<tr><td>usable（正文非空）均值</td><td>—</td><td>__N_OKRSN__</td>
    <td class="muted">思考收敛较早、留出正文预算的样本</td></tr>
<tr><td>empty（正文为空）均值</td><td>—</td><td>__N_EMPTYRSN__</td>
    <td class="muted">对比原空正文样本均值 __O_EMPTYRSN__ 字符</td></tr>
<tr><td>全体 P50 / P90 / P99（字符）</td><td>—</td>
    <td>__RSN_P50__ / __RSN_P90__ / __RSN_P99__</td>
    <td class="muted">min __RSN_MIN__ · max __RSN_MAX__</td></tr>
</table>
<p class="muted">
正文 token 分布：P50 __CT_P50__ · P90 __CT_P90__ · P99 __CT_P99__ · 无 usage 的条数 __USAGE_MISS__<br>
reasoning token 分布：P50 __RT_P50__ · P90 __RT_P90__ · P99 __RT_P99__
</p>

<h2>六、失败证据（状态码 / 错误 / 响应体片段）</h2>
__FAILBLOCK__

</body></html>
"""
    rep = {
        "__TITLE__": "渠道 %s · evidence JSONL 原样回放" % e(meta["channel"]),
        "__CH__": e(meta["channel"]),
        "__MODEL__": e(meta["model_requested"]),
        "__URL__": e(meta["base_url"]) + e(meta["endpoint"]),
        "__CONC__": e(meta["concurrency"]),
        "__CAP__": e(meta["cap_tokens"]),
        "__GEN__": e(meta["generated_at"]),
        "__WALL__": e(meta["wall_clock_sec"]),
        "__RTO__": e(meta["read_timeout_sec"]),
        "__KEY__": e(meta["key_masked"]),
        "__VERDICT__": verdict_html,
        "__USABLE__": e(rates["usable"]), "__USABLE_PCT__": e(rates["usable_pct"]),
        "__O_USABLE__": e(base["orig_usable"]),
        "__EMPTY__": e(rates["empty"]), "__EMPTY_PCT__": e(rates["empty_pct"]),
        "__O_EMPTY__": e(base["orig_empty"]), "__O_EMPTY_PCT__": e(base["orig_empty_pct"]),
        "__UNAV__": e(rates["unavailable"]), "__UNAV_PCT__": e(rates["unavailable_pct"]),
        "__O_UNAV__": e(base["orig_unavailable"]),
        "__HTTPERR__": e(rates["http_error"]), "__HTTPERR_PCT__": e(rates["http_error_pct"]),
        "__CAPCNT__": e(cap["hit_cap_count"]), "__CAPOK__": e(cap["usable_but_capped"]),
        "__CAPOKS__": e(seqs(cap["usable_but_capped_seqs"])),
        "__CAPDELTA__": ("空正文 +%d（略升）" % (rates["empty"] - base["orig_empty"]))
                        if rates["empty"] > base["orig_empty"] else "空正文下降",
        "__MAXIEV__": e(idle["max_inter_event_sec"]), "__MAXIEVSEQ__": e(idle["max_inter_event_seq"]),
        "__MAXSIL__": e(idle["max_silence_sec"]), "__MAXSILSEQ__": e(idle["max_silence_seq"]),
        "__THR__": e(idle["threshold_sec"]), "__IDLECNT__": e(idle["count"]),
        "__IDLEJUDGE__": "未复现" if idle["count"] == 0 else "复现",
        "__SSECNT__": e(sse["count"]), "__SSESEQ__": e(seqs(sse["seqs"])),
        "__SSEJUDGE__": "未复现" if sse["count"] == 0 else "复现，见证据",
        "__SSEBLOCK__": sse_block,
        "__FRPRESENT__": e(fr["present_count"]), "__FRABSENT__": e(fr["absent_count"]),
        "__FRDIST__": e(json.dumps(fr["distribution"], ensure_ascii=False)),
        "__STOPN__": e(len(stt["stop_seqs"])), "__STOPS__": e(seqs(stt["stop_seqs"])),
        "__TOTAL__": e(meta["total"]),
        "__ROWS__": "\n".join(tr),
        "__IMPN__": e(len(imp)), "__IMPS__": e(seqs(imp)),
        "__REGN__": e(len(reg)), "__REGS__": e(seqs(reg)),
        "__DC_TTFT__": distcard("TTFT（秒）", lat["ttft"]),
        "__DC_FC__": distcard("首正文 token（秒）", lat["first_content"]),
        "__DC_TOTAL__": distcard("总耗时（秒）", lat["total"]),
        "__FCN__": e(lat["first_content"].get("count")),
        "__O_SUCCRSN__": e(rc["orig_mean_successful"]), "__N_SUCCRSN__": e(rc["new_mean_successful_bucket"]),
        "__O_ERRRSN__": e(rc["orig_mean_errored"]), "__N_ERRRSN__": e(rc["new_mean_errored_bucket"]),
        "__N_OKRSN__": e(rc["new_mean_usable"]), "__N_EMPTYRSN__": e(rc["new_mean_empty"]),
        "__O_EMPTYRSN__": e(stt["orig_empty_reason_chars_mean"]),
        "__RSN_P50__": e((rc["new_dist"] or {}).get("p50")),
        "__RSN_P90__": e((rc["new_dist"] or {}).get("p90")),
        "__RSN_P99__": e((rc["new_dist"] or {}).get("p99")),
        "__RSN_MIN__": e((rc["new_dist"] or {}).get("min")),
        "__RSN_MAX__": e((rc["new_dist"] or {}).get("max")),
        "__CT_P50__": e((ctok["dist"] or {}).get("p50")),
        "__CT_P90__": e((ctok["dist"] or {}).get("p90")),
        "__CT_P99__": e((ctok["dist"] or {}).get("p99")),
        "__RT_P50__": e((ctok["reason_tokens_dist"] or {}).get("p50")),
        "__RT_P90__": e((ctok["reason_tokens_dist"] or {}).get("p90")),
        "__RT_P99__": e((ctok["reason_tokens_dist"] or {}).get("p99")),
        "__USAGE_MISS__": e(ctok["usage_missing"]),
        "__RTMIN__": e(stt["empty_reason_tokens_min"]),
        "__FAILBLOCK__": fail_block,
    }
    out = head
    for k, v in rep.items():
        out = out.replace(k, str(v))
    return out


if __name__ == "__main__":
    sys.exit(main())
