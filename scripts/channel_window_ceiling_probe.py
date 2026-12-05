#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""渠道窗口上限 + cached 字段可信度探针（共用前缀走缓存，省预算）。

设计要点
--------
1. **cached 可信度**：同一份全新随机文本连发两发。正规语义是
   cold → cached≈0，warm → cached≈90%+。若 cold 就报高命中率，则该渠道
   的 cached 字段不可信（多上游池上报不一致）。
2. **窗口上限**：一次冷启动建 1.0M 前缀，之后每一档都在**同一前缀上追加**
   尾部文本。追加后还是同一前缀，缓存应当命中，因此第 2 档起按缓存读
   计价（约 ¥1.2/M），不必每档付全价。
3. **不假设窗口值**：从最小档往上走，遇到第一次非 200 就停，记录原文。
   不把 1,048,576 当先验 —— 319 已经证明机房池可能完全不设限。

用法
----
    python scripts/channel_window_ceiling_probe.py --channels 331 448 344
    python scripts/channel_window_ceiling_probe.py --channels 331 --dry-run
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import random
import sys
import time
import urllib.error
import urllib.request

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from longctx_cache_window_probe import (  # noqa: E402
    TTLS, USER_TEXT, MAX_OUT, build_body, build_filler, cached_of,
    calibrate, classify, post, prompt_of, MAX_ATTEMPTS,
)
from probe_safety_guardrail import get_relay_key, pinned_key  # noqa: E402

GATEWAY = "https://pinducloud.com.cn"
MODEL = "kimi-k3"
WINDOW_OFFICIAL = 1048576
BASE_PREFIX_TOKENS = 1000000
STAIRS = [1050000, 1350000, 1650000, 2544402]
ROOM_MIB_DEFAULT = 7.95
# 余额护栏：低于这个数就停（new_api 的 remain_quota / 500000 = USD，1 USD ≈ ¥7.1）
MIN_QUOTA_USD = 1.0


# --------------------------------------------------------------- 余额护栏
def quota_usd(pat: str, timeout: float = 20.0):
    """读当前中转 key 的剩余额度（USD）。失败返回 None，不阻断。"""
    try:
        req = urllib.request.Request(
            GATEWAY + "/api/token/?p=0&size=50",
            headers={"Authorization": "Bearer " + pat, "New-Api-User": "1"})
        d = json.loads(urllib.request.urlopen(req, timeout=timeout).read().decode())
        for it in (d.get("data") or {}).get("items", []):
            if it.get("key", "").startswith("TG7J"):
                return (it.get("remain_quota") or 0) / 500000.0
    except Exception:
        return None
    return None


# ------------------------------------------------------- cached 字段可信度
def cache_credibility(url: str, key: str, timeout: float) -> dict:
    """同一份全新文本 cold / warm 各一发，判断 cached 上报是否符合语义。"""
    tag = "可信度校验-%s" % hashlib.sha256(
        ("%f" % time.time()).encode()).hexdigest()[:10]
    filler = build_filler(random.randrange(1 << 30), 3000)
    sys_text = "%s\n%s" % (tag, filler)
    body = build_body(MODEL, sys_text)

    rec = {"kind": "credibility", "chars": len(sys_text)}
    for tag_name, wait in (("cold", 0.0), ("warm", 2.0)):
        if wait:
            time.sleep(wait)
        r = post(url, key, body, timeout)
        rec[tag_name] = r
        rec[tag_name + "_pt"] = prompt_of(r)
        rec[tag_name + "_cached"] = cached_of(r)

    c0, c1 = rec["cold_cached"], rec["warm_cached"]
    p0, p1 = rec["cold_pt"], rec["warm_pt"]
    r0 = (c0 / p0) if p0 else 0.0
    r1 = (c1 / p1) if p1 else 0.0

    if rec["cold"]["status"] != 200:
        label, verdict = "unavailable", "冷启动未成功（%s），无法判定" % rec["cold"]["status"]
    elif r0 > 0.5:
        label = "untrusted-reported-on-first-request"
        verdict = ("首次请求即报 %.1f%% 命中 —— cached 字段上报不可信" % (r0 * 100))
    elif r1 > 0.5:
        label = "trusted"
        verdict = "cold %.1f%% → warm %.1f%%：语义正确，cached 可信" % (r0 * 100, r1 * 100)
    else:
        label = "no-cache-observed"
        verdict = "cold %.1f%% → warm %.1f%%：未观测到缓存命中，无法判定" % (r0 * 100, r1 * 100)
    rec["judge"] = {"label": label, "verdict": verdict,
                    "cold_ratio": round(r0, 4), "warm_ratio": round(r1, 4)}
    return rec


# ----------------------------------------------------------- 窗口台阶
def window_stairs(url: str, key: str, ratio: float, ch: int, room: int,
                  timeout: float, stairs, pat: str, out_rows: list,
                  base_prefix_tokens: int = BASE_PREFIX_TOKENS):
    """一次冷建前缀，之后同前缀追加，逐档向上探，遇非 200 即止。"""
    seed = int(hashlib.sha256(("%s-window" % ch).encode()).hexdigest()[:8], 16)
    nonce = "窗口水位-%d-%d" % (ch, seed % 100000)

    base_chars = max(int(base_prefix_tokens * ratio), 1000)
    base_filler = build_filler(seed, base_chars)
    base_sys = "%s\n%s" % (nonce, base_filler)
    base_pt = None

    ceiling = None
    first_reject = None
    for idx, tgt in enumerate(stairs):
        tail_tokens = max(tgt - base_prefix_tokens, 0)
        tail_chars = max(int(tail_tokens * ratio), 0)
        tail = build_filler(seed + 1, tail_chars) if tail_chars else ""
        sys_text = (base_sys + "\n" + tail) if tail else base_sys
        body = build_body(MODEL, sys_text)

        capped = False
        while len(body) > room and tail_chars > 1000:
            tail_chars = int(tail_chars * room / len(body) * 0.98)
            tail = build_filler(seed + 1, tail_chars)
            sys_text = base_sys + "\n" + tail
            body = build_body(MODEL, sys_text)
            capped = True

        arm = {"kind": "stair", "channel": ch, "target_tokens": tgt,
               "chars": len(sys_text), "body_mib": round(len(body) / 1048576.0, 3),
               "body_bytes": len(body), "body_capped": capped,
               "shared_prefix": idx > 0}
        print("\n  [档 %d] 目标 %d token · body %.2f MiB%s"
              % (idx + 1, tgt, len(body) / 1048576.0,
                 "（复用前缀，应走缓存）" if idx > 0 else "（冷启动）"))

        r = post(url, key, body, timeout)
        arm["probe"] = r
        pt, ck = prompt_of(r), cached_of(r)
        arm["prompt_tokens"], arm["cached_tokens"] = pt, ck
        arm["cached_ratio"] = round(ck / pt, 4) if pt else None
        print("     HTTP=%-5s %6.1fs prompt=%-9s cached=%-9s layer=%s"
              % (r.get("status"), r.get("elapsed_s") or 0, pt, ck, r.get("layer")))
        if r.get("status") != 200 and r.get("raw_head"):
            print("        %s" % r["raw_head"][:170].replace("\n", " "))
        out_rows.append(arm)

        if r.get("status") == 200:
            if base_pt is None:
                base_pt = pt
            ceiling = {"target": tgt, "actual_prompt_tokens": pt,
                       "body_mib": arm["body_mib"]}
        else:
            first_reject = {"target": tgt, "status": r.get("status"),
                            "layer": r.get("layer"),
                            "raw": (r.get("raw_head") or "")[:300]}
            # 额度不足不是窗口信号，标记后停止
            if "quota" in (r.get("raw_head") or "").lower():
                first_reject["note"] = "余额不足，非窗口信号"
            break

        # 余额护栏
        if pat:
            q = quota_usd(pat)
            if q is not None:
                print("     余额 ¥%.2f" % (q * 7.1))
                if q < MIN_QUOTA_USD:
                    print("     [停] 余额低于护栏 %.1f USD" % MIN_QUOTA_USD)
                    break

    return {"kind": "window", "channel": ch,
            "ceiling": ceiling, "first_reject": first_reject,
            "official_window": WINDOW_OFFICIAL,
            "ratio_to_official": (round(ceiling["actual_prompt_tokens"] / WINDOW_OFFICIAL, 3)
                                  if ceiling else None)}


# ------------------------------------------------------------------ 主流程
def run_channel(ch: int, args, raw_key: str, pat: str, out_rows: list):
    url = args.gateway.rstrip("/") + "/v1/chat/completions"
    key = pinned_key(raw_key, ch)
    room = int(args.max_body_mib * 1024 * 1024)
    print("\n" + "=" * 78)
    print("渠道 %s · %s" % (ch, MODEL))
    print("=" * 78)

    if pat:
        q = quota_usd(pat)
        if q is not None:
            print("起始余额 ¥%.2f" % (q * 7.1))

    print("\n[1/2] cached 字段可信度")
    cred = cache_credibility(url, key, args.timeout)
    cred["channel"] = ch
    print("   cold %s  pt=%s cached=%s" % (cred["cold"]["status"],
          cred["cold_pt"], cred["cold_cached"]))
    print("   warm %s  pt=%s cached=%s" % (cred["warm"]["status"],
          cred["warm_pt"], cred["warm_cached"]))
    print("   => %s：%s" % (cred["judge"]["label"], cred["judge"]["verdict"]))
    out_rows.append(cred)

    print("\n[2/2] 窗口台阶（标定 + 逐档上探）")
    cal = calibrate(url, key, MODEL, args.timeout)
    ratio = cal.get("chars_per_token")
    if not ratio or ratio <= 0:
        ratio = 1.3
        cal["fallback_ratio_used"] = ratio
        print("   标定失败，回落 chars/token=%.2f" % ratio)
    else:
        print("   %d 字 → %d token，chars/token=%.4f"
              % (cal["chars"], cal["prompt_tokens"], ratio))
    cal["channel"] = ch
    cal["kind"] = "calibration"
    out_rows.append(cal)

    w = window_stairs(url, key, ratio, ch, room, args.timeout,
                      args.stairs, pat, out_rows, args.base_prefix)
    out_rows.append(w)
    if w["ceiling"]:
        print("\n   窗口上限 ≥ %d token（body %.2f MiB）"
              % (w["ceiling"]["actual_prompt_tokens"], w["ceiling"]["body_mib"]))
    if w["first_reject"]:
        print("   首次拒绝：目标 %d → %s / %s"
              % (w["first_reject"]["target"], w["first_reject"]["status"],
                 w["first_reject"]["layer"]))
    return w


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--channels", nargs="+", type=int, default=[331, 448, 344])
    ap.add_argument("--gateway", default=GATEWAY)
    ap.add_argument("--max-body-mib", type=float, default=ROOM_MIB_DEFAULT)
    ap.add_argument("--timeout", type=float, default=1200.0)
    ap.add_argument("--stairs", type=int, nargs="+", default=STAIRS)
    ap.add_argument("--base-prefix", type=int, default=BASE_PREFIX_TOKENS)
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--out", default=None)
    args = ap.parse_args()

    if args.dry_run:
        print("计划：渠道 %s" % args.channels)
        print("  每渠道：cached 可信度 2 发（约 2.2k token）")
        print("          + 标定 1 发（约 38k token）")
        print("          + 台阶 %s，共用前缀" % args.stairs)
        need = sum(args.stairs) / 1e6 * 12
        print("  单渠道冷成本上限约 ¥%.2f（实际因缓存命中远低于此）" % need)
        print("  三渠道冷成本上限约 ¥%.2f" % (need * len(args.channels)))
        return 0

    raw_key = get_relay_key()
    try:
        import site_creds
        pat = site_creds.resolve("cn", "pat")
    except Exception:
        pat = None
    print("Key <masked>-%s" % raw_key[-8:])

    rows = []
    summary = []
    for ch in args.channels:
        try:
            w = run_channel(ch, args, raw_key, pat, rows)
            cred = next((r for r in rows
                         if r.get("kind") == "credibility" and r["channel"] == ch), {})
            summary.append({
                "channel": ch,
                "cache_trust": cred.get("judge", {}).get("label"),
                "cache_verdict": cred.get("judge", {}).get("verdict"),
                "window_ceiling_tokens": (w.get("ceiling") or {}).get("actual_prompt_tokens"),
                "window_body_mib": (w.get("ceiling") or {}).get("body_mib"),
                "first_reject": w.get("first_reject"),
                "ratio_to_official": w.get("ratio_to_official"),
            })
        except Exception as e:
            print("   渠道 %s 异常：%s" % (ch, e))
            summary.append({"channel": ch, "error": str(e)[:200]})

    print("\n" + "=" * 78)
    print("汇总")
    print("=" * 78)
    for s in summary:
        if s.get("error"):
            print("  ch=%-4s ERROR %s" % (s["channel"], s["error"]))
            continue
        print("  ch=%-4s cached=%-34s 窗口≥%-9s (%.2f MiB, %s×官方)  首拒=%s"
              % (s["channel"], s["cache_trust"], s["window_ceiling_tokens"],
                 s["window_body_mib"] or 0, s["ratio_to_official"],
                 (s["first_reject"] or {}).get("status")))

    out = args.out or os.path.join(
        os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
        "reports", "_channel_window_%s.json" % "_".join(str(c) for c in args.channels))
    payload = {"generated": time.strftime("%Y-%m-%d %H:%M:%S"),
               "gateway": args.gateway, "model": MODEL,
               "official_window": WINDOW_OFFICIAL,
               "base_prefix_tokens": BASE_PREFIX_TOKENS,
               "stairs": args.stairs, "summary": summary, "rows": rows}
    os.makedirs(os.path.dirname(out), exist_ok=True)
    with open(out, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, indent=2)
    print("\n落盘 %s" % out)
    return 0


if __name__ == "__main__":
    sys.exit(main())
