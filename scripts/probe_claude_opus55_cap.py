#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Claude 输出上限 / 64000 截断专项探针（参数化，可复用）。

背景：评估报告里 Claude Opus 5.5 那一次「恰好停在 64,000 输出 token 被截断」，
需要判定这是模型硬上限、网关钳制，还是预算配置不足。

三种探针（--mode 选择，默认 both）：

  probe     零成本上限探测（每渠道 2 个请求）
    P1  max_tokens=999999  → 上游生成前直接 400，报文回显真实上限；成本 $0
    P2  max_tokens=64000 + 极短提示 → 确认网关接受、且不被静默钳制

  truncate  真实截断（每渠道 1 个请求，成本约 $1.30/次）
    T1  max_tokens=64000 + 长文生成提示 → 观察 finish_reason / usage / 是否撞顶

用法：
  # 只做零成本探测
  python scripts/probe_claude_opus55_cap.py --channel 92 --channel 93 --mode probe

  # 零成本探测 + 真实 64000 截断
  python scripts/probe_claude_opus55_cap.py --channel 92 --channel 93 --mode both

  # 自定义上限 / 站点
  python scripts/probe_claude_opus55_cap.py --site global --channel 92 \
      --model claude-opus-5-5 --max-tokens 64000 --mode truncate

凭据：一律从 site_creds 解析（PINDU_<SITE>_PAT / _TOKEN），走 Pin 机制
`<pat>-<channel>` 直通目标渠道，绝不硬编码、绝不打印 Key。

证据落盘：_tasks/claude_opus55_cap_evidence/（每用例一份 .txt + 汇总 results.json）
"""
import argparse
import json
import os
import sys
import time
import urllib.error
import urllib.request

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "scripts"))
import site_creds as S

DEFAULT_SITE = "global"
DEFAULT_MODEL = "claude-opus-5-5"
DEFAULT_MAX = 64000
DEFAULT_OUT = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                           "_tasks", "claude_opus55_cap_evidence")

TINY_PROMPT = "Reply with exactly: OK"

# 长文生成提示：明确要求不要提前收尾，尽可能把输出预算吃满
LONG_PROMPT = (
    "Write an exhaustive technical specification for a distributed video rendering "
    "pipeline. Cover, in this order and in full detail: (1) job intake and queueing, "
    "(2) frame partitioning and sharding, (3) worker scheduling and fair sharing, "
    "(4) GPU memory management, (5) retry and idempotency semantics, (6) artifact "
    "storage and lifecycle, (7) observability and SLOs, (8) failure injection and "
    "chaos testing, (9) cost model, (10) capacity planning. For every section give "
    "concrete schemas, pseudocode, and numeric parameters. Do not summarize, do not "
    "stop early, and do not ask for confirmation: keep writing until you reach the "
    "output limit. This is a maximum-length capability test."
)


def pinned_key(site, channel):
    """取站点推理令牌（sk-）并剥离历史 -<数字> 后缀，按 Pin 机制拼目标渠道。

    注意：/v1/* 推理接口只认 sk- 令牌，管理员 PAT 仅适用于 /api/* 管理接口，
    拿 PAT 打推理接口会得到 401 Invalid token。
    """
    raw = (S.resolve(site, "token") or S.resolve(site, "pat") or "").strip()
    if not raw:
        raise SystemExit("站点 %r 未配置 PINDU_%s_TOKEN / _PAT" % (site, site.upper()))
    parts = raw.split("-")
    if len(parts) >= 3 and parts[-1].isdigit():
        raw = "-".join(parts[:-1]).strip()
    return "%s-%d" % (raw, channel)


def post(base, key, body, timeout):
    req = urllib.request.Request(
        base + "/v1/chat/completions",
        data=json.dumps(body, ensure_ascii=False).encode("utf-8"),
        headers={"Authorization": "Bearer " + key, "Content-Type": "application/json"},
        method="POST")
    t0 = time.time()
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.getcode(), round(time.time() - t0, 1), r.read().decode("utf-8", "replace"), dict(r.headers)
    except urllib.error.HTTPError as e:
        return e.code, round(time.time() - t0, 1), e.read().decode("utf-8", "replace"), dict(e.headers or {})
    except Exception as e:
        return 0, round(time.time() - t0, 1), "%s: %s" % (type(e).__name__, e), {}


def post_stream(base, key, body, timeout):
    """流式请求：逐块读取并记录首字时间、块数、增量字节，用于区分「卡死」与「慢」。"""
    body = dict(body)
    body["stream"] = True
    req = urllib.request.Request(
        base + "/v1/chat/completions",
        data=json.dumps(body, ensure_ascii=False).encode("utf-8"),
        headers={"Authorization": "Bearer " + key, "Content-Type": "application/json",
                 "Accept": "text/event-stream"},
        method="POST")
    t0 = time.time()
    chunks, text, reasoning, usage, finish = [], [], [], None, None
    ttft = None
    try:
        r = urllib.request.urlopen(req, timeout=timeout)
    except urllib.error.HTTPError as e:
        return e.code, round(time.time() - t0, 1), e.read().decode("utf-8", "replace"), dict(e.headers or {}), {}
    except Exception as e:
        return 0, round(time.time() - t0, 1), "%s: %s" % (type(e).__name__, e), {}, {}
    try:
        for raw in r:
            line = raw.decode("utf-8", "replace").strip()
            if not line.startswith("data:"):
                continue
            payload = line[5:].strip()
            if payload == "[DONE]":
                continue
            try:
                o = json.loads(payload)
            except Exception:
                continue
            c0 = (o.get("choices") or [{}])[0]
            d = c0.get("delta") or {}
            if (d.get("content") or d.get("reasoning_content")) and ttft is None:
                ttft = round(time.time() - t0, 2)
            if d.get("reasoning_content"):
                reasoning.append(d["reasoning_content"])
            if d.get("content"):
                text.append(d["content"])
            if c0.get("finish_reason"):
                finish = c0["finish_reason"]
            if o.get("usage"):
                usage = o["usage"]
            chunks.append(payload)
    except Exception as e:
        finish = finish or ("STREAM_ERR: %s" % type(e).__name__)
    elapsed = round(time.time() - t0, 1)
    meta = {"ttft_s": ttft, "sse_chunks": len(chunks), "finish_reason": finish,
            "content_chars": len("".join(text)), "reasoning_chars": len("".join(reasoning)),
            "usage": usage, "raw_bytes": sum(len(c) for c in chunks)}
    return 200, elapsed, json.dumps(meta, ensure_ascii=False), dict(r.headers or {}), meta



def request_id(hdr):
    for k in ("X-Oneapi-Request-Id", "x-oneapi-request-id", "Request-Id", "x-request-id"):
        if hdr.get(k):
            return hdr[k]
    return None


def summarize(tag, channel, case, code, secs, raw, hdr, mt):
    rec = {"case": tag, "channel": channel, "probe": case, "http": code,
           "elapsed_s": secs, "max_tokens": mt, "request_id": request_id(hdr),
           "raw_bytes": len(raw), "raw_head": raw[:600]}
    if code != 200:
        try:
            d = json.loads(raw)
            err = d.get("error") if isinstance(d.get("error"), dict) else d
            rec["error_type"] = err.get("type") or err.get("code")
            rec["error_message"] = err.get("message") or d.get("message")
        except Exception:
            rec["error_message"] = raw[:600]
        return rec
    try:
        d = json.loads(raw)
    except Exception:
        rec["parse_error"] = True
        return rec
    ch = (d.get("choices") or [{}])[0]
    msg = ch.get("message") or {}
    u = d.get("usage") or {}
    content = msg.get("content") or ""
    reasoning = msg.get("reasoning_content") or ""
    rt = (u.get("completion_tokens_details") or {}).get("reasoning_tokens")
    ct = u.get("completion_tokens")
    rec.update(
        finish_reason=ch.get("finish_reason"),
        content_chars=len(content),
        reasoning_chars=len(reasoning),
        usage=u,
        prompt_tokens=u.get("prompt_tokens"),
        completion_tokens=ct,
        reasoning_tokens=rt,
        # 撞顶判定：completion 等于请求上限即被硬切
        hit_cap=(ct is not None and mt is not None and ct >= mt),
        reasoning_share=(round(rt / ct, 4) if (rt and ct) else None),
        tok_per_s=(round(ct / secs, 1) if (ct and secs) else None),
        content_tail=content[-200:],
    )
    return rec


def run_case(base, site, channel, model, case, mt, prompt, timeout):
    body = {"model": model, "messages": [{"role": "user", "content": prompt}],
            "max_tokens": mt, "stream": False}
    code, secs, raw, hdr = post(base, pinned_key(site, channel), body, timeout)
    tag = "ch%d_%s" % (channel, case)
    rec = summarize(tag, channel, case, code, secs, raw, hdr, mt)
    os.makedirs(DEFAULT_OUT if not OUTDIR else OUTDIR, exist_ok=True)
    d = OUTDIR or DEFAULT_OUT
    with open(os.path.join(d, tag + ".txt"), "w", encoding="utf-8") as f:
        f.write("CASE %s\nCHANNEL %s\nMODEL %s\nSTATUS %s\nSECONDS %s\nREQUEST %s\n\n%s"
                % (tag, channel, model, code, secs, json.dumps(body, ensure_ascii=False), raw))
    print("%-26s http=%-4s %7.1fs finish=%-8s completion=%-7s cap=%-6s tok/s=%-7s %s"
          % (tag, code, secs, rec.get("finish_reason"), rec.get("completion_tokens"),
             rec.get("hit_cap"), rec.get("tok_per_s"),
             (rec.get("error_message") or "")[:120].replace("\n", " ")))
    return rec


OUTDIR = None


def run_stream_case(base, site, channel, model, case, mt, prompt, timeout):
    """流式 64000：记录首字耗时、SSE 块数、finish_reason 与 usage，判定卡死/慢/正常截断。"""
    body = {"model": model, "messages": [{"role": "user", "content": prompt}],
            "max_tokens": mt, "stream": True}
    code, secs, raw, hdr, meta = post_stream(base, pinned_key(site, channel), body, timeout)
    tag = "ch%d_%s" % (channel, case)
    d = OUTDIR or DEFAULT_OUT
    os.makedirs(d, exist_ok=True)
    rec = {"case": tag, "channel": channel, "probe": case, "http": code,
           "elapsed_s": secs, "max_tokens": mt, "request_id": request_id(hdr),
           "stream": meta}
    if code != 200:
        rec["error_message"] = raw[:600]
    with open(os.path.join(d, tag + ".txt"), "w", encoding="utf-8") as f:
        f.write("CASE %s\nCHANNEL %s\nMODEL %s\nSTATUS %s\nSECONDS %s\nREQUEST %s\n\n%s"
                % (tag, channel, model, code, secs, json.dumps(body, ensure_ascii=False)[:400], raw[:4000]))
    u = (meta or {}).get("usage") or {}
    print("%-26s http=%-4s %7.1fs ttft=%-7s chunks=%-5s finish=%-10s completion=%-7s reasoning=%-7s"
          % (tag, code, secs, (meta or {}).get("ttft_s"), (meta or {}).get("sse_chunks"),
             (meta or {}).get("finish_reason"), u.get("completion_tokens"),
             (u.get("completion_tokens_details") or {}).get("reasoning_tokens")))
    return rec


def main():
    global OUTDIR
    ap = argparse.ArgumentParser()
    ap.add_argument("--site", default=DEFAULT_SITE, help="cn / global / video，默认 global")
    ap.add_argument("--channel", type=int, action="append", required=True,
                    help="目标渠道号，可重复：--channel 92 --channel 93")
    ap.add_argument("--model", default=DEFAULT_MODEL)
    ap.add_argument("--max-tokens", type=int, default=DEFAULT_MAX, help="被测上限，默认 64000")
    ap.add_argument("--over-limit", type=int, default=999999, help="零成本探测用的超限值")
    ap.add_argument("--mode", choices=["probe", "truncate", "both", "stream"], default="both")
    ap.add_argument("--timeout", type=float, default=1800.0, help="单请求超时秒数，默认 1800")
    ap.add_argument("--stream-timeout", type=float, default=900.0, help="流式看门狗秒数，默认 900")
    ap.add_argument("--out", default=None, help="证据目录，默认 _tasks/claude_opus55_cap_evidence")
    a = ap.parse_args()

    OUTDIR = a.out or DEFAULT_OUT
    base = S.base_url(a.site).rstrip("/")
    print("SITE=%s BASE=%s MODEL=%s MAX_TOKENS=%d MODE=%s" % (a.site, base, a.model, a.max_tokens, a.mode))
    print("EVIDENCE=%s\n" % OUTDIR)

    results = []
    for ch in a.channel:
        if a.mode in ("probe", "both"):
            results.append(run_case(base, a.site, ch, a.model, "P1_over_limit",
                                    a.over_limit, TINY_PROMPT, a.timeout))
            results.append(run_case(base, a.site, ch, a.model, "P2_accept_max",
                                    a.max_tokens, TINY_PROMPT, a.timeout))
        if a.mode in ("truncate", "both"):
            results.append(run_case(base, a.site, ch, a.model, "T1_truncate",
                                    a.max_tokens, LONG_PROMPT, a.timeout))
        if a.mode == "stream":
            rec = run_stream_case(base, a.site, ch, a.model, "S1_stream_64000",
                                  a.max_tokens, LONG_PROMPT, a.stream_timeout)
            results.append(rec)

    os.makedirs(OUTDIR, exist_ok=True)
    path = os.path.join(OUTDIR, "results.json")
    with open(path, "w", encoding="utf-8") as f:
        json.dump(results, f, ensure_ascii=False, indent=2)
    print("\nWROTE", path)


if __name__ == "__main__":
    main()
