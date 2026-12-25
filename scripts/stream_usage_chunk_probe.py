#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
脚本名称: stream_usage_chunk_probe.py
功能描述: 逐 chunk 解剖流式响应的 usage —— 看它是「只在末块整块下发」，
          还是「每个 chunk 都带、甚至均摊到每片」

背景
----
  排查「usage 是不是分片的 / 有没有均分到每一个 chunk」这类疑点。
  OpenAI 规范的形态是：最后一个 chunk 单独带一次完整 usage（choices 为空），
  其余 chunk 的 usage 为 null。但部分网关/上游会把 usage 重复塞进每个 chunk，
  或把总量按片均摊，客户端一累加就会翻倍。

  本脚本把原始 SSE 逐行留档，给出：
    * chunks_total / chunks_with_usage（含序号）
    * 各 usage chunk 的原始字典
    * 分布结论 final_only / every_chunk / none / partial

用法
----
    python scripts/stream_usage_chunk_probe.py --self-test
    python scripts/stream_usage_chunk_probe.py --channels 531 --model deepseek-v4.1-flash-1214 --dry-run
    python scripts/stream_usage_chunk_probe.py --channels 531 --model deepseek-v4.1-flash-1214
    python scripts/stream_usage_chunk_probe.py --channels 531 --model X --arms on

范围
----
  只做 OpenAI Chat（/v1/chat/completions）：stream_options.include_usage 是
  Chat 协议字段，Messages / Responses 没有这个键，不做无意义迁移。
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

GATEWAY_DEFAULT = "https://pinducloud.com.cn"
MODEL_DEFAULT = "deepseek-v4.1-flash-1214"
PROMPT = "1+1=? 用一句话回答。"
MAX_TOKENS = 32
TIMEOUT = 180
ARMS = {"on": True, "off": False}


# ----------------------------------------------------------------- 凭据
def get_relay_key() -> str:
    if site_creds is not None:
        try:
            k = site_creds.resolve("cn", "token")
            if k:
                return k
        except Exception:
            pass
    for name in ("PINDU_CN_TOKEN", "NEWAPI_ADMIN_KEY", "NEWAPI_KEY"):
        v = os.environ.get(name)
        if v:
            return v.strip()
    try:
        import winreg
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Environment") as reg:
            for name in ("PINDU_CN_TOKEN", "NEWAPI_ADMIN_KEY"):
                try:
                    v, _ = winreg.QueryValueEx(reg, name)
                    if v:
                        return v.strip()
                except OSError:
                    pass
    except Exception:
        pass
    raise RuntimeError("未找到 relay Key（PINDU_CN_TOKEN / NEWAPI_ADMIN_KEY）")


def pinned_key(raw: str, channel: str) -> str:
    base = (raw or "").strip()
    parts = base.split("-")
    if len(parts) >= 3 and parts[-1].isdigit():
        base = "-".join(parts[:-1])
    return "%s-%s" % (base, channel)


def mask_key(k: str) -> str:
    """全程不落任何片段：Key 只在 pinned_key() 内部使用。"""
    return "<masked>"


# ----------------------------------------------------------------- 构造
def build_payload(model: str, include_usage: bool) -> dict:
    return {
        "model": model,
        "messages": [{"role": "user", "content": PROMPT}],
        "max_tokens": MAX_TOKENS,
        "stream": True,
        "stream_options": {"include_usage": bool(include_usage)},
    }


# ----------------------------------------------------------------- 解析
def parse_sse_line(line: str):
    """'data: {...}' → dict；'[DONE]' → 'DONE'；其余 → None。"""
    s = (line or "").strip()
    if not s or s.startswith(":"):
        return None
    if not s.startswith("data:"):
        return None
    body = s[5:].strip()
    if body == "[DONE]":
        return "DONE"
    try:
        return json.loads(body)
    except Exception:
        return {"_unparsed": body[:200]}


def classify(chunks: list) -> dict:
    """chunks: [{'usage': dict|None, ...}]，给出 usage 分布结论。"""
    idx_with = [i for i, c in enumerate(chunks) if isinstance(c.get("usage"), dict)]
    vals = [chunks[i]["usage"] for i in idx_with]
    n = len(chunks)
    if not idx_with:
        dist = "none"
    elif len(idx_with) == 1 and idx_with[0] >= n - 2:
        dist = "final_only"
    elif len(idx_with) == n and n > 1:
        dist = "every_chunk"
    else:
        dist = "partial"
    same = bool(vals) and all(v == vals[0] for v in vals)
    return {
        "chunks_total": n,
        "chunks_with_usage": idx_with,
        "usage_values": vals,
        "distribution": dist,
        "all_usage_equal": same,
    }


VERDICT_TEXT = {
    "none": "全程没有 usage 实体块（include_usage=false 的协议预期）",
    "final_only": "只有末块（含倒数第二块）带一次完整 usage —— 符合 OpenAI 规范，未分片",
    "every_chunk": "每一个 chunk 都带 usage —— 重复下发，客户端累加会翻倍",
    "partial": "部分 chunk 带 usage —— 非标准形态，需看序号与数值",
}


# ----------------------------------------------------------------- 请求
def post_stream(url: str, key: str, payload: dict, timeout: float) -> dict:
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        url, data=body,
        headers={"Content-Type": "application/json",
                 "Authorization": "Bearer " + key,
                 "Accept": "text/event-stream",
                 "User-Agent": "dsh-stream-usage-chunk-probe"})
    out = {"status": None, "error": None, "raw_lines": [], "chunks": [],
           "elapsed_s": None, "headers": {}}
    t0 = time.time()
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            out["status"] = resp.status
            out["headers"] = {k.lower(): v for k, v in resp.headers.items()}
            for raw in resp:
                line = raw.decode("utf-8", errors="replace").rstrip("\r\n")
                out["raw_lines"].append(line)
                parsed = parse_sse_line(line)
                if parsed == "DONE":
                    out["chunks"].append({"_done": True})
                elif isinstance(parsed, dict):
                    out["chunks"].append(parsed)
    except urllib.error.HTTPError as e:
        out["status"] = e.code
        try:
            out["error"] = e.read().decode("utf-8", errors="replace")[:800]
        except Exception:
            pass
    except Exception as e:
        out["error"] = "%s: %s" % (type(e).__name__, e)
    out["elapsed_s"] = round(time.time() - t0, 2)
    return out


# ----------------------------------------------------------------- 自检
def self_test() -> int:
    ok = True

    def chk(name, cond, extra=""):
        nonlocal ok
        print("  %-46s %s %s" % (name, "PASS" if cond else "FAIL", extra))
        ok = ok and bool(cond)

    print("自检 1：SSE 行解析")
    chk("data JSON", parse_sse_line('data: {"a":1}') == {"a": 1})
    chk("data DONE", parse_sse_line("data: [DONE]") == "DONE")
    chk("空行忽略", parse_sse_line("") is None)
    chk("注释行忽略", parse_sse_line(": ping") is None)

    print("自检 2：分布判定")
    U = {"prompt_tokens": 5, "completion_tokens": 3, "total_tokens": 8}
    fin = classify([{"choices": [{}], "usage": None}] * 5 + [{"choices": [], "usage": U}])
    chk("末块单次 → final_only", fin["distribution"] == "final_only", fin["distribution"])
    eve = classify([{"choices": [{}], "usage": U}] * 6)
    chk("每块都带 → every_chunk", eve["distribution"] == "every_chunk")
    none = classify([{"choices": [{}], "usage": None}] * 4)
    chk("全程无 → none", none["distribution"] == "none")
    part = classify([{"choices": [{}], "usage": None}, {"choices": [{}], "usage": U},
                     {"choices": [{}], "usage": None}, {"choices": [{}], "usage": None}])
    chk("中间夹一块 → partial", part["distribution"] == "partial")
    chk("同值判定", eve["all_usage_equal"] is True)

    print("\nSELF-TEST %s" % ("PASS" if ok else "FAIL"))
    return 0 if ok else 1


# ----------------------------------------------------------------- 主流程
def main() -> int:
    ap = argparse.ArgumentParser(description="逐 chunk usage 分布探针（OpenAI Chat 流式）")
    ap.add_argument("--channels", nargs="+", default=["531"])
    ap.add_argument("--model", default=MODEL_DEFAULT)
    ap.add_argument("--arms", default="on,off", help="include_usage 臂：on,off")
    ap.add_argument("--gateway", default=GATEWAY_DEFAULT)
    ap.add_argument("--endpoint", default=None,
                    help="完整 URL 覆盖，例如 https://api.deepseek.com/v1/chat/completions")
    ap.add_argument("--key-file", default=None,
                    help="从文件读 Key（官方直连时用，避免 Key 落到命令行/日志）")
    ap.add_argument("--no-pin", action="store_true",
                    help="不按渠道号拼 -<channel> 后缀，直接把 Key 原样使用")
    ap.add_argument("--timeout", type=float, default=TIMEOUT)
    ap.add_argument("--out", default=None)
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--self-test", action="store_true")
    args = ap.parse_args()

    if args.self_test:
        return self_test()

    arms = [a.strip() for a in args.arms.split(",") if a.strip()]
    for a in arms:
        if a not in ARMS:
            raise SystemExit("--arms 只支持 on / off，收到 %r" % a)

    print("计划：渠道 %s · %s · 臂 %s（include_usage=%s）"
          % (",".join(args.channels), args.model, arms,
             [ARMS[a] for a in arms]))
    print("      预计请求 %d 次（只做流式，不含非流式对照）"
          % (len(args.channels) * len(arms)))
    if args.dry_run:
        print("\n[dry-run] 未发送任何请求。")
        for a in arms:
            print("  [%s] payload = %s" % (a, json.dumps(build_payload(args.model, ARMS[a]), ensure_ascii=False)))
        return 0

    if args.key_file:
        raw_key = Path(args.key_file).read_text(encoding="utf-8").strip()
    else:
        raw_key = get_relay_key()
    print("Key %s" % mask_key(raw_key))
    url = args.endpoint or (args.gateway.rstrip("/") + "/v1/chat/completions")
    print("Endpoint %s" % url)
    rows, summary = [], {}
    t_all = time.time()

    for ch in args.channels:
        key = raw_key if args.no_pin else pinned_key(raw_key, ch)
        print("\n" + "=" * 78)
        print("渠道 %s · %s · POST %s" % (ch, args.model, url))
        print("=" * 78)
        for arm in arms:
            payload = build_payload(args.model, ARMS[arm])
            print("  [usage %-3s] 发送 ..." % arm, end=" ", flush=True)
            r = post_stream(url, key, payload, args.timeout)
            if r["status"] != 200:
                print("HTTP %s %5.2fs | %s" % (r["status"], r["elapsed_s"] or 0,
                                               (r["error"] or "")[:120].replace("\n", " ")))
                rows.append({"channel": ch, "arm": arm, "status": r["status"],
                             "elapsed_s": r["elapsed_s"], "error": r["error"],
                             "request": payload, "distribution": None})
                continue
            c = classify(r["chunks"])
            c.update({"channel": ch, "arm": arm, "status": r["status"],
                      "elapsed_s": r["elapsed_s"], "request": payload,
                      "verdict": VERDICT_TEXT[c["distribution"]],
                      "chunks": r["chunks"], "raw_lines": r["raw_lines"],
                      "headers": r["headers"]})
            rows.append(c)
            summary.setdefault(ch, {})[arm] = {
                "distribution": c["distribution"],
                "chunks_total": c["chunks_total"],
                "chunks_with_usage": c["chunks_with_usage"],
                "usage_values": c["usage_values"],
            }
            print("HTTP 200 %5.2fs chunks=%-3d usage块=%s → %s"
                  % (r["elapsed_s"] or 0, c["chunks_total"],
                     c["chunks_with_usage"] or "无", c["distribution"]))
            for i in c["chunks_with_usage"]:
                print("      块 #%d usage = %s" % (i, json.dumps(c["usage_values"][c["chunks_with_usage"].index(i)], ensure_ascii=False)))
            time.sleep(1)

    dur = round(time.time() - t_all, 1)
    out = {"meta": {"suite": "流式 usage 逐 chunk 分布",
                    "gateway": args.gateway, "model": args.model,
                    "channels": args.channels, "arms": arms,
                    "started_at": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(t_all)),
                    "duration_s": dur, "key": "<masked>"},
           "summary": summary, "rows": rows}
    out_path = args.out or str(ROOT / "reports" / ("_stream_usage_chunks_%s.json" % "_".join(args.channels)))
    Path(out_path).parent.mkdir(parents=True, exist_ok=True)
    Path(out_path).write_text(json.dumps(out, ensure_ascii=False, indent=2), encoding="utf-8")
    print("\n" + "=" * 78)
    print("汇总（%.1fs）" % dur)
    for ch, arms_s in summary.items():
        for arm, s in arms_s.items():
            print("  渠道 %-4s usage=%-3s chunks=%d usage块序号=%s → %s"
                  % (ch, arm, s["chunks_total"], s["chunks_with_usage"], s["distribution"]))
    print("\n落盘 %s" % out_path)
    return 0


if __name__ == "__main__":
    sys.exit(main())
