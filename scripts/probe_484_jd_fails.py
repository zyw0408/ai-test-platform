#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""渠道 484（腾讯云tokenhub_kimi-k3.1-pro）· 对标京东 k3.1-pro 报告的 14 个 FAIL 项

只复现京东报告列出的不通过项，不扩项、不加基线组：
  A 推理参数 EX-EFFORT-{none,medium,invalid}-{JSON,SSE}   期望 4xx
  B 输出预算 EX-OUT-OVER  max_completion_tokens=1048577   期望 4xx
  C 缓存枚举 EX-CACHE-INVALID-mode  prompt_cache_options.mode 非法  期望 4xx
  D 文件与视频 FILES-VIDEO  上传小视频 → 期望 200 且返回 file id
  E Responses RESP-STREAM  流式事件每个都要有整数 sequence_number 且严格递增
  F Responses RESP-TOOL    函数工具 → 期望 200 / object=response / status=completed / output 非空
  G 上下文缓存 TTL-001(5m,180s) TTL-006(1h,301s) TTL-007(1h,600s)
      写入同一长前缀 → 等到读点 → 复读，期望 cached_tokens>0

TTL 三条臂各自独立计时、并发执行：写入完成时刻 w，读到 w+wait。总墙钟 ≈ 10.5 分钟。

用法：
  python probe_484_jd_fails.py --dry-run          # 只打印计划与请求体骨架，不发请求
  python probe_484_jd_fails.py --out <json>       # 实跑，证据落盘
Key 由 site_creds 解析后拼成 sk-xxx-484 定点路由；脚本不打印明文 Key。
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import threading
import time
import urllib.error
import urllib.request
import uuid

sys.path.insert(0, r"D:\AI接入测试平台\scripts")
import site_creds as S  # noqa: E402

GATEWAY_DEFAULT = "https://pinducloud.com.cn"
MODEL = "kimi-k3.1-pro"
CHANNEL = "484"
EVID_DIR = r"D:\AI接入测试平台\_tasks\484_jd_fails_evidence"
DEFAULT_OUT = os.path.join(EVID_DIR, "evidence_484_jd_fails.json")
VIDEO_CANDIDATES = [
    r"D:\AI接入测试平台\_attic\root-junk\.tmp_480p_mini.mp4",
    r"D:\AI接入测试平台\_attic\root-junk\gen_test.mp4",
]
TIMEOUT = 300
MAX_OUT = 256


# ------------------------------------------------------------------ 凭据与 HTTP
def pinned_key() -> str:
    """测试令牌 + -<channel> 定点钉住；不返回给调用方打印。"""
    tok = S.resolve("cn", "token")
    return tok + "-" + CHANNEL


def _headers(key: str, extra: dict | None = None) -> dict:
    h = {"Authorization": "Bearer " + key, "Content-Type": "application/json"}
    if extra:
        h.update(extra)
    return h


def post_json(url: str, payload: dict, key: str, stream: bool = False) -> dict:
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(url, data=body, headers=_headers(key), method="POST")
    rec = {"url": url, "request_body": payload, "status": None, "resp_text": "",
           "headers": {}, "elapsed_ms": None, "sse_events": None, "error": None}
    t0 = time.time()
    try:
        resp = urllib.request.urlopen(req, timeout=TIMEOUT)
        rec["status"] = resp.status
        rec["headers"] = dict(resp.headers.items())
        if stream:
            events = []
            for line in resp:
                s = line.decode("utf-8", errors="replace").rstrip("\r\n")
                events.append(s)
                if len(events) >= 4000:
                    break
            rec["sse_events"] = events
            rec["resp_text"] = "\n".join(events)[:20000]
        else:
            rec["resp_text"] = resp.read().decode("utf-8", errors="replace")[:40000]
    except urllib.error.HTTPError as e:
        rec["status"] = e.code
        try:
            rec["resp_text"] = e.read().decode("utf-8", errors="replace")[:20000]
        except Exception:
            rec["resp_text"] = ""
        rec["headers"] = dict(e.headers.items()) if e.headers else {}
    except Exception as e:  # noqa: BLE001
        rec["error"] = "%s: %s" % (type(e).__name__, e)
    rec["elapsed_ms"] = round((time.time() - t0) * 1000, 1)
    return rec


def post_multipart(url: str, key: str, filepath: str, fields: dict) -> dict:
    boundary = "----probe484" + uuid.uuid4().hex
    parts = []
    for k, v in fields.items():
        parts.append(("--%s\r\nContent-Disposition: form-data; name=\"%s\"\r\n\r\n%s\r\n"
                      % (boundary, k, v)).encode("utf-8"))
    with open(filepath, "rb") as f:
        blob = f.read()
    parts.append(("--%s\r\nContent-Disposition: form-data; name=\"file\"; filename=\"%s\"\r\n"
                  "Content-Type: video/mp4\r\n\r\n" % (boundary, os.path.basename(filepath))).encode("utf-8"))
    parts.append(blob)
    parts.append(("\r\n--%s--\r\n" % boundary).encode("utf-8"))
    body = b"".join(parts)
    h = {"Authorization": "Bearer " + key,
         "Content-Type": "multipart/form-data; boundary=" + boundary}
    req = urllib.request.Request(url, data=body, headers=h, method="POST")
    rec = {"url": url, "request_body": {"multipart": fields, "file": os.path.basename(filepath),
                                        "file_bytes": len(blob)},
           "status": None, "resp_text": "", "headers": {}, "elapsed_ms": None, "error": None}
    t0 = time.time()
    try:
        resp = urllib.request.urlopen(req, timeout=TIMEOUT)
        rec["status"] = resp.status
        rec["headers"] = dict(resp.headers.items())
        rec["resp_text"] = resp.read().decode("utf-8", errors="replace")[:20000]
    except urllib.error.HTTPError as e:
        rec["status"] = e.code
        try:
            rec["resp_text"] = e.read().decode("utf-8", errors="replace")[:20000]
        except Exception:
            rec["resp_text"] = ""
    except Exception as e:  # noqa: BLE001
        rec["error"] = "%s: %s" % (type(e).__name__, e)
    rec["elapsed_ms"] = round((time.time() - t0) * 1000, 1)
    return rec


def as_json(text: str):
    try:
        return json.loads(text)
    except Exception:
        return None


def cached_tokens(payload) -> int:
    """兼容 OpenAI / Kimi / Anthropic 三种记账位置。"""
    if not isinstance(payload, dict):
        return 0
    u = payload.get("usage") or {}
    for path in (("prompt_tokens_details", "cached_tokens"),
                 ("prompt_cache_hit_tokens",),
                 ("cache_read_input_tokens",),
                 ("input_tokens_details", "cached_tokens")):
        cur = u
        ok = True
        for p in path:
            if isinstance(cur, dict) and p in cur:
                cur = cur[p]
            else:
                ok = False
                break
        if ok and isinstance(cur, (int, float)):
            return int(cur)
    return 0


def long_prompt(nonce: str, repeats: int = 1952) -> str:
    return ("Benchmark test nonce %s. Respond with 1. " % nonce) + ("hello " * repeats)


# ------------------------------------------------------------------ 用例
def case_effort(gateway: str, key: str, value: str, stream: bool) -> dict:
    cid = "EX-EFFORT-%s-%s" % (value, "SSE" if stream else "JSON")
    payload = {"model": MODEL,
               "messages": [{"role": "user", "content": "只回复 ok"}],
               "max_tokens": 64,
               "reasoning_effort": value}
    if stream:
        payload["stream"] = True
    rec = post_json(gateway + "/v1/chat/completions", payload, key, stream=stream)
    st = rec["status"]
    ok = isinstance(st, int) and 400 <= st < 500
    return {"case": cid, "expect": "HTTP 4xx（%s 不在 K3 支持的 low/high/max）" % value,
            "verdict": "PASS" if ok else "FAIL",
            "actual_http": st,
            "note": ("已拒绝" if ok else
                     ("接受并返回 %s%s" % (st, "（流式已收到数据）" if rec.get("sse_events") else ""))),
            "rec": rec}


def case_out_over(gateway: str, key: str) -> dict:
    payload = {"model": MODEL,
               "messages": [{"role": "user", "content": "只回复 ok"}],
               "max_completion_tokens": 1048577}
    rec = post_json(gateway + "/v1/chat/completions", payload, key)
    st = rec["status"]
    ok = isinstance(st, int) and 400 <= st < 500
    return {"case": "EX-OUT-OVER", "expect": "HTTP 4xx（max_completion_tokens 超上限 1048576）",
            "verdict": "PASS" if ok else "FAIL", "actual_http": st,
            "note": "已拒绝" if ok else "接受并返回 %s" % st, "rec": rec}


def case_cache_mode(gateway: str, key: str, mode: str) -> dict:
    payload = {"model": MODEL,
               "messages": [{"role": "user", "content": "只回复 ok"}],
               "max_tokens": 64,
               "prompt_cache_options": {"mode": mode, "ttl": "5m"}}
    rec = post_json(gateway + "/v1/chat/completions", payload, key)
    st = rec["status"]
    ok = isinstance(st, int) and 400 <= st < 500
    return {"case": "EX-CACHE-INVALID-mode[%s]" % mode,
            "expect": "HTTP 4xx（非法 mode 枚举）", "verdict": "PASS" if ok else "FAIL",
            "actual_http": st, "note": "已拒绝" if ok else "接受并返回 %s" % st, "rec": rec}


def case_files_video(gateway: str, key: str) -> dict:
    path = next((p for p in VIDEO_CANDIDATES if os.path.exists(p)), None)
    if not path:
        return {"case": "FILES-VIDEO", "expect": "上传成功且返回 file id", "verdict": "SKIP",
                "actual_http": None, "note": "本地无可用小视频样本", "rec": None}
    attempts = []
    for purpose in ("video", "file-extract"):
        rec = post_multipart(gateway + "/v1/files", key, path, {"purpose": purpose})
        body = as_json(rec["resp_text"])
        fid = (body or {}).get("id") if isinstance(body, dict) else None
        attempts.append({"purpose": purpose, "status": rec["status"], "file_id": fid,
                         "resp_head": rec["resp_text"][:300]})
        if rec["status"] == 200 and fid:
            rec["request_body"]["purpose_used"] = purpose
            return {"case": "FILES-VIDEO", "expect": "上传成功且返回 file id", "verdict": "PASS",
                    "actual_http": rec["status"], "note": "purpose=%s, id=%s" % (purpose, fid),
                    "attempts": attempts, "rec": rec}
    return {"case": "FILES-VIDEO", "expect": "上传成功且返回 file id", "verdict": "FAIL",
            "actual_http": attempts[-1]["status"], "note": "两种 purpose 均未返回 file id",
            "attempts": attempts, "rec": None}


def case_resp_stream(gateway: str, key: str) -> dict:
    payload = {"model": MODEL, "input": "只回复 ok", "max_output_tokens": 256, "stream": True}
    rec = post_json(gateway + "/v1/responses", payload, key, stream=True)
    st = rec["status"]
    events = []
    for line in (rec.get("sse_events") or []):
        if line.startswith("data:"):
            obj = as_json(line[5:].strip())
            if isinstance(obj, dict):
                events.append(obj)
    missing, seqs = [], []
    for ev in events:
        sn = ev.get("sequence_number")
        if isinstance(sn, int):
            seqs.append(sn)
        else:
            missing.append(ev.get("type") or "?")
    strictly = all(b > a for a, b in zip(seqs, seqs[1:])) if len(seqs) > 1 else False
    ok = st == 200 and bool(events) and not missing and strictly
    return {"case": "RESP-STREAM",
            "expect": "HTTP 200；每个事件都有整数 sequence_number 且严格递增",
            "verdict": "PASS" if ok else "FAIL", "actual_http": st,
            "note": "事件 %d 个，缺 sequence_number %d 个%s，递增=%s" % (
                len(events), len(missing),
                ("（%s）" % ",".join(sorted(set(missing))[:5]) if missing else ""), strictly),
            "events_without_seq": sorted(set(missing))[:10],
            "sequence_numbers": seqs[:60], "rec": rec}


def case_resp_tool(gateway: str, key: str) -> dict:
    payload = {"model": MODEL,
               "input": "北京现在天气怎么样？请调用 lookup 工具。",
               "max_output_tokens": 512,
               "tools": [{"type": "function", "name": "lookup",
                          "description": "查询城市天气",
                          "parameters": {"type": "object",
                                         "properties": {"city": {"type": "string"}},
                                         "required": ["city"]}}],
               "tool_choice": "auto"}
    rec = post_json(gateway + "/v1/responses", payload, key)
    st = rec["status"]
    body = as_json(rec["resp_text"]) or {}
    ok = (st == 200 and body.get("object") == "response"
          and body.get("status") == "completed"
          and bool(body.get("output"))
          and isinstance(body.get("created_at"), (int, float)))
    return {"case": "RESP-TOOL",
            "expect": "HTTP 200；object=response；status=completed；output 非空；created_at 数值",
            "verdict": "PASS" if ok else "FAIL", "actual_http": st,
            "note": "object=%s status=%s output_items=%s created_at=%s" % (
                body.get("object"), body.get("status"),
                len(body.get("output") or []) if isinstance(body, dict) else None,
                type(body.get("created_at")).__name__),
            "rec": rec}


def ttl_arm(gateway: str, key: str, cid: str, ttl: str, wait_s: int, out: list, idx: int) -> None:
    nonce = "%s-%s-%d" % (CHANNEL, cid, int(time.time()))
    prompt = long_prompt(nonce)
    payload = {"model": MODEL,
               "messages": [{"role": "user", "content": prompt}],
               "max_tokens": MAX_OUT,
               "prompt_cache_options": {"mode": "implicit", "ttl": ttl}}
    w = post_json(gateway + "/v1/chat/completions", payload, key)
    w_body = as_json(w["resp_text"]) or {}
    w_done = time.time()
    time.sleep(max(0.0, w_done + wait_s - time.time()))
    r = post_json(gateway + "/v1/chat/completions", payload, key)
    r_body = as_json(r["resp_text"]) or {}
    hit = cached_tokens(r_body)
    ok = hit > 0
    res = {"case": cid, "expect": "ttl=%s 等待 %ds 后复读应命中（cached_tokens>0）" % (ttl, wait_s),
           "verdict": "PASS" if ok else "FAIL",
           "actual_http": [w["status"], r["status"]],
           "note": "cached_tokens=%d（写入 cached=%d）" % (hit, cached_tokens(w_body)),
           "write": w, "read": r}
    out[idx] = res


# ------------------------------------------------------------------ 主流程
def main() -> int:
    global MODEL, CHANNEL
    ap = argparse.ArgumentParser()
    ap.add_argument("--url", default=GATEWAY_DEFAULT)
    ap.add_argument("--channel", default=CHANNEL)
    ap.add_argument("--model", default=MODEL)
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--only", default="", help="逗号分隔：effort,out,cache,files,resp,ttl")
    ap.add_argument("--out", default=DEFAULT_OUT)
    args = ap.parse_args()

    MODEL, CHANNEL = args.model, args.channel
    gateway = args.url.rstrip("/")
    only = {x.strip() for x in args.only.split(",") if x.strip()}

    def on(name):
        return not only or name in only

    if args.dry_run:
        plan = [("EX-EFFORT-{none,medium,invalid}-{JSON,SSE}", 6, "chat 非法 reasoning_effort → 期望 4xx"),
                ("EX-OUT-OVER", 1, "max_completion_tokens=1048577 → 期望 4xx"),
                ("EX-CACHE-INVALID-mode[readonly|bogus_mode]", 2, "prompt_cache_options.mode 非法 → 期望 4xx"),
                ("FILES-VIDEO", "1~2", "上传 %s → 期望 file id" % os.path.basename(VIDEO_CANDIDATES[0])),
                ("RESP-STREAM", 1, "responses 流式 → sequence_number 全整数且递增"),
                ("RESP-TOOL", 1, "responses 函数工具 → 200/completed/output 非空"),
                ("TTL-001|TTL-006|TTL-007", 6, "5m@180s / 1h@301s / 1h@600s 各写一次读一次"),
                ]
        total = 6 + 1 + 2 + 2 + 1 + 1 + 6
        print("渠道=%s 模型=%s 网关=%s" % (CHANNEL, MODEL, gateway))
        for cid, n, desc in plan:
            print("  %-46s 请求 %-4s %s" % (cid, n, desc))
        print("合计 ≤%d 请求；墙钟 ≈ %.1f 分钟（TTL 三臂并发）" % (total, 600 / 60 + 0.5))
        print("Key 形态：<site token>-<channel>（不打印）")
        return 0

    key = pinned_key()
    results, lock = [], threading.Lock()

    def run_serial():
        if on("effort"):
            for v in ("none", "medium", "invalid"):
                for stream in (False, True):
                    r = case_effort(gateway, key, v, stream)
                    with lock:
                        results.append(r)
                    print("  [done] %-28s HTTP=%s %s" % (r["case"], r["actual_http"], r["verdict"]))
        if on("out"):
            r = case_out_over(gateway, key)
            with lock:
                results.append(r)
            print("  [done] %-28s HTTP=%s %s" % (r["case"], r["actual_http"], r["verdict"]))
        if on("cache"):
            for mode in ("readonly", "bogus_mode"):
                r = case_cache_mode(gateway, key, mode)
                with lock:
                    results.append(r)
                print("  [done] %-28s HTTP=%s %s" % (r["case"], r["actual_http"], r["verdict"]))
        if on("files"):
            r = case_files_video(gateway, key)
            with lock:
                results.append(r)
            print("  [done] %-28s HTTP=%s %s" % (r["case"], r["actual_http"], r["verdict"]))
        if on("resp"):
            for fn in (case_resp_stream, case_resp_tool):
                r = fn(gateway, key)
                with lock:
                    results.append(r)
                print("  [done] %-28s HTTP=%s %s" % (r["case"], r["actual_http"], r["verdict"]))

    t_serial = threading.Thread(target=run_serial, daemon=True)
    t_serial.start()

    ttl_slots = [None, None, None]
    ttl_plan = [("TTL-001", "5m", 180), ("TTL-006", "1h", 301), ("TTL-007", "1h", 600)]
    if on("ttl"):
        ttl_threads = [threading.Thread(target=ttl_arm,
                                       args=(gateway, key, cid, ttl, wait, ttl_slots, i),
                                       daemon=True)
                       for i, (cid, ttl, wait) in enumerate(ttl_plan)]
        for t in ttl_threads:
            t.start()
            time.sleep(1.2)  # 错开写入，避免三臂同时撞上游限流
    t_serial.join()
    if on("ttl"):
        for t in ttl_threads:
            t.join()
        for r in ttl_slots:
            if r:
                results.append(r)
                print("  [done] %-28s HTTP=%s %s  %s" % (r["case"], r["actual_http"],
                                                         r["verdict"], r["note"]))

    order = {"EX-EFFORT-none-JSON": 1, "EX-EFFORT-medium-JSON": 2, "EX-EFFORT-invalid-JSON": 3,
             "EX-EFFORT-none-SSE": 4, "EX-EFFORT-medium-SSE": 5, "EX-EFFORT-invalid-SSE": 6,
             "EX-OUT-OVER": 7, "EX-CACHE-INVALID-mode[readonly]": 8, "EX-CACHE-INVALID-mode[bogus_mode]": 9,
             "FILES-VIDEO": 10, "RESP-STREAM": 11, "RESP-TOOL": 12,
             "TTL-001": 13, "TTL-006": 14, "TTL-007": 15}
    results.sort(key=lambda r: order.get(r["case"], 99))

    print("\n%-40s %-6s %-6s %s" % ("用例", "HTTP", "判定", "说明"))
    print("-" * 108)
    for r in results:
        print("%-40s %-6s %-6s %s" % (r["case"], r["actual_http"], r["verdict"], r["note"]))

    summary = {"channel": CHANNEL, "model": MODEL, "gateway": gateway,
               "generated_at": time.strftime("%Y-%m-%d %H:%M:%S"),
               "total": len(results),
               "pass": sum(1 for r in results if r["verdict"] == "PASS"),
               "fail": sum(1 for r in results if r["verdict"] == "FAIL"),
               "skip": sum(1 for r in results if r["verdict"] == "SKIP"),
               "cases": results}
    os.makedirs(os.path.dirname(args.out) or ".", exist_ok=True)
    with open(args.out, "w", encoding="utf-8") as f:
        json.dump(summary, f, ensure_ascii=False, indent=1)
    print("\nSUMMARY total=%d pass=%d fail=%d skip=%d | 证据: %s" % (
        summary["total"], summary["pass"], summary["fail"], summary["skip"], args.out))
    return 0


if __name__ == "__main__":
    sys.exit(main())
