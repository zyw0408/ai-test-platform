#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
脚本名称: space_body_ceiling_probe.py
功能描述: 纯空格梯度压测 —— 找「请求体字节上限」在哪，并确认它是否早于 token 窗口撞墙

背景
----
  Kimi tokenizer 对连续空格有极高压缩比（实测 ~99.99 字节/ token）。所以：
    * 16 MiB 纯空格 ≈ 160,020 token，离 1,048,576 窗口还差 6.5 倍；
    * 用空格**永远探不到** token 窗口，只会先撞 body 字节墙。
  本脚本就是用这个特性把「字节墙」单独量出来，供高密度文本方案反推可用体积。

与旧脚本的关系
--------------
  移植自 _attic/scripts/scripts/spaces_stress_audit.py 的空格臂（去掉 vision、
  thinking 字段、四处写死的渠道），改成 --channels / --model 参数化，并补上
  逐档的 body 字节、B/T 比率、错误分层。

用法
----
    python scripts/space_body_ceiling_probe.py --self-test
    python scripts/space_body_ceiling_probe.py --channels 166 319 --dry-run
    python scripts/space_body_ceiling_probe.py --channels 166 319
    python scripts/space_body_ceiling_probe.py --channels 319 --mib 8,16,16.5,17,18
    python scripts/space_body_ceiling_probe.py --channels 531 --model deepseek-v4.1-flash-1214 --path /v1/messages --mib 70

协议
----
  --path 默认 /v1/chat/completions（OpenAI Chat）。传 /v1/messages 走 Anthropic
  Messages：body 结构对本用例兼容（content 为字符串、max_tokens 必填已有），
  仅额外补 anthropic-version 头。空格臂的 body 大小在两协议下同构。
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
MODEL_DEFAULT = "kimi-k3"
DEFAULT_MIB = "1,2,4,6,8,10,12,14,16,16.5,17,20,24"
MAX_TOKENS = 10
RETRY_CODES = (429, 500, 502, 503, 504)
MAX_ATTEMPTS = 2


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
    tail = k.rsplit("-", 1)[-1] if "-" in k else ""
    return "<masked>-%s" % tail if tail else "<masked>"


def build_body(model: str, spaces: int) -> bytes:
    payload = {
        "model": model,
        "messages": [{"role": "user", "content": "hello" + (" " * spaces)}],
        "max_tokens": MAX_TOKENS,
    }
    return json.dumps(payload, ensure_ascii=False).encode("utf-8")


def classify(text: str, status) -> str:
    t = (text or "").lower()
    if "exceeds limit" in t and "message size" in t:
        return "upstream(body 字节超限)"
    if "context" in t and ("length" in t or "window" in t):
        return "upstream(上下文超限)"
    if "1048576" in t:
        return "upstream(上下文超限)"
    if "insufficient_user_quota" in t or "预扣费" in t:
        return "gateway-billing(预扣费/配额)"
    if status == 413 or ("request" in t and "body" in t and "large" in t):
        return "gateway(body 超限)"
    if "sensitive" in t or "content policy" in t or "审核" in t:
        return "safety(内容审核)"
    if status == 429:
        return "gateway(限流 429)"
    if status == 200:
        return "ok"
    return "其他"


def post(url: str, key: str, body: bytes, timeout: float,
         extra_headers: dict | None = None) -> dict:
    headers = {
        "Content-Type": "application/json",
        "Authorization": "Bearer " + key,
        "User-Agent": "dsh-space-ceiling-probe",
    }
    if extra_headers:
        headers.update(extra_headers)
    out = {"status": None, "elapsed_s": None, "error": None, "usage": None,
           "cache_headers": {}, "raw_head": ""}
    raw, hdrs = "", {}
    for i in range(MAX_ATTEMPTS):
        req = urllib.request.Request(url, headers=headers, data=body)
        t0 = time.time()
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                out["status"] = resp.status
                raw = resp.read().decode("utf-8", errors="replace")
                hdrs = dict(resp.headers.items())
        except urllib.error.HTTPError as e:
            out["status"] = e.code
            try:
                raw = e.read().decode("utf-8", errors="replace")
                hdrs = dict(e.headers.items())
            except Exception:
                pass
        except Exception as e:
            out["error"] = "%s: %s" % (type(e).__name__, e)
            out["elapsed_s"] = round(time.time() - t0, 2)
            if i < MAX_ATTEMPTS - 1:
                time.sleep(3)
                continue
            out["layer"] = classify(out["error"], None)
            return out
        out["elapsed_s"] = round(time.time() - t0, 2)
        out["cache_headers"] = {k: v for k, v in hdrs.items()
                                if "cache" in k.lower() or k.lower().startswith("msh-")}
        out["raw_head"] = raw[:500]
        try:
            parsed = json.loads(raw)
            if isinstance(parsed, dict):
                out["usage"] = parsed.get("usage")
        except Exception:
            pass
        out["layer"] = classify(raw, out["status"])
        if out["status"] in RETRY_CODES and i < MAX_ATTEMPTS - 1:
            time.sleep(5)
            continue
        return out
    return out


def prompt_tokens_of(res: dict):
    u = res.get("usage") or {}
    for k in ("prompt_tokens", "input_tokens"):
        v = u.get(k)
        if isinstance(v, int):
            return v
    return None


def cached_of(res: dict) -> int:
    u = res.get("usage") or {}
    det = u.get("prompt_tokens_details") or {}
    for v in (det.get("cached_tokens"), u.get("cached_tokens"),
              u.get("cache_read_input_tokens")):
        if isinstance(v, int):
            return v
    return 0


def staircase(rows: list) -> dict:
    """从结果里读出：最大成功体积、首个失败体积、失败文案、字节墙估算。"""
    ok = [r for r in rows if r.get("status") == 200]
    bad = [r for r in rows if r.get("status") != 200]
    out = {"max_ok_mib": max([r["mib"] for r in ok], default=None),
           "max_ok_bytes": max([r["body_bytes"] for r in ok], default=None),
           "max_ok_tokens": max([r["prompt_tokens"] for r in ok
                                 if r.get("prompt_tokens")], default=None)}
    if bad:
        first = sorted(bad, key=lambda r: r["body_bytes"])[0]
        out.update({"first_fail_mib": first["mib"],
                    "first_fail_bytes": first["body_bytes"],
                    "first_fail_status": first["status"],
                    "first_fail_layer": first.get("layer"),
                    "first_fail_msg": (first.get("raw_head") or "")[:300]})
        if out["max_ok_bytes"]:
            out["ceiling_bytes_range"] = [out["max_ok_bytes"],
                                          first["body_bytes"]]
            out["ceiling_mib_range"] = [out["max_ok_mib"], first["mib"]]
    return out


def self_test() -> int:
    ok = True

    def chk(name, cond, extra=""):
        nonlocal ok
        print("  %-44s %s %s" % (name, "PASS" if cond else "FAIL", extra))
        ok = ok and bool(cond)

    print("自检 1：body 构造")
    b = build_body("kimi-k3", 1_000_000)
    d = json.loads(b.decode())
    chk("空格 1 字节", len(d["messages"][0]["content"]) == 1_000_005,
        "len=%d" % len(d["messages"][0]["content"]))
    chk("body 略大于空格数", len(b) > 1_000_000, "bytes=%d" % len(b))
    chk("无 thinking 字段", "thinking" not in d)

    print("自检 2：错误分层")
    chk("字节超限",
        classify("Invalid request: total message size 32000005 exceeds limit 16777216", 400)
        == "upstream(body 字节超限)")
    chk("上下文超限", classify("context length exceeded", 400) == "upstream(上下文超限)")
    chk("成功", classify("{}", 200) == "ok")

    print("自检 3：阶梯判定")
    rows = [{"mib": 1, "status": 200, "body_bytes": 1048600, "prompt_tokens": 10020},
            {"mib": 16, "status": 200, "body_bytes": 16777200, "prompt_tokens": 160020},
            {"mib": 24, "status": 400, "body_bytes": 25165800,
             "layer": "upstream(body 字节超限)", "raw_head": "exceeds limit"}]
    s = staircase(rows)
    chk("最大成功 = 16 MiB", s["max_ok_mib"] == 16)
    chk("首个失败 = 24 MiB", s["first_fail_mib"] == 24)
    chk("区间给出", s["ceiling_mib_range"] == [16, 24])

    print("自检 4：空格能到达的 token 上限（关键算术）")
    for mib in (8, 16, 24, 32):
        tok = int(mib * 1048576 / 99.99)
        print("      %2d MiB 空格 → 约 %,d token（窗口 1,048,576 的 %.1f%%）"
              .replace("%,d", "%d") % (mib, tok, tok * 100.0 / 1048576))

    print("\nSELF-TEST %s" % ("PASS" if ok else "FAIL"))
    return 0 if ok else 1


def main() -> int:
    ap = argparse.ArgumentParser(description="纯空格梯度：找请求体字节墙")
    ap.add_argument("--channels", nargs="+", default=["166", "319"])
    ap.add_argument("--model", default=MODEL_DEFAULT)
    ap.add_argument("--mib", default=DEFAULT_MIB, help="空格体积梯度（MiB，逗号分隔）")
    ap.add_argument("--gateway", default=GATEWAY_DEFAULT)
    ap.add_argument("--path", default="/v1/chat/completions",
                    help="默认 /v1/chat/completions；/v1/messages 走 Anthropic Messages")
    ap.add_argument("--timeout", type=float, default=240.0)
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--self-test", action="store_true")
    ap.add_argument("--out", default=None)
    args = ap.parse_args()

    if args.self_test:
        return self_test()

    mibs = [float(x) for x in str(args.mib).replace(" ", "").split(",") if x]
    print("计划：渠道 %s · %s · %d 档空格梯度 %s MiB"
          % (",".join(args.channels), args.model, len(mibs), mibs))
    print("      预计请求 %d 次；总上传约 %.1f MiB；token 消耗约 %d（空格高压缩，很便宜）"
          % (len(args.channels) * len(mibs),
             sum(mibs) * len(args.channels),
             int(sum(mibs) * len(args.channels) * 1048576 / 99.99)))
    if args.dry_run:
        print("\n[dry-run] 未发送任何请求。")
        return 0

    raw_key = get_relay_key()
    print("Key %s" % mask_key(raw_key))
    rows_all, summary = [], {}
    t_all = time.time()
    path = args.path if args.path.startswith("/") else "/" + args.path
    url = args.gateway.rstrip("/") + path
    extra = ({"anthropic-version": "2023-06-01"} if "/messages" in path else {})
    print("端点 POST %s%s" % (url, "（anthropic-version: 2023-06-01）" if extra else ""))

    for ch in args.channels:
        key = pinned_key(raw_key, ch)
        print("\n" + "=" * 78)
        print("渠道 %s · %s" % (ch, args.model))
        print("=" * 78)
        rows = []
        for mib in mibs:
            spaces = int(mib * 1048576)
            body = build_body(args.model, spaces)
            print("  [%5.1f MiB] body %,d 字节 ...".replace("%,d", "%d")
                  % (mib, len(body)), end=" ", flush=True)
            r = post(url, key, body, args.timeout, extra)
            pt = prompt_tokens_of(r)
            bpt = round(len(body) / pt, 2) if pt else None
            rec = {"channel": ch, "path": path, "mib": mib, "spaces": spaces,
                   "body_bytes": len(body), "status": r.get("status"),
                   "elapsed_s": r.get("elapsed_s"), "prompt_tokens": pt,
                   "cached": cached_of(r), "bytes_per_token": bpt,
                   "layer": r.get("layer"), "raw_head": r.get("raw_head"),
                   "cache_headers": r.get("cache_headers"),
                   "error": r.get("error")}
            rows.append(rec)
            rows_all.append(rec)
            if r.get("status") == 200:
                print("HTTP 200 %6.1fs pt=%-9s B/T=%-8s cached=%s"
                      % (r.get("elapsed_s") or 0, pt, bpt, cached_of(r)))
            else:
                print("HTTP %-5s %6.1fs %s | %s"
                      % (r.get("status"), r.get("elapsed_s") or 0,
                         r.get("layer"),
                         (r.get("raw_head") or r.get("error") or "")[:110]
                         .replace("\n", " ")))
            time.sleep(1)
        s = staircase(rows)
        summary[ch] = s
        print("\n  ── 渠道 %s 字节墙 ──" % ch)
        print("     最大成功 %s MiB（body %s 字节，%s token）"
              % (s.get("max_ok_mib"), s.get("max_ok_bytes"), s.get("max_ok_tokens")))
        if s.get("first_fail_mib"):
            print("     首个失败 %.1f MiB（HTTP %s / %s）"
                  % (s["first_fail_mib"], s["first_fail_status"], s.get("first_fail_layer")))
            print("     原文 %s" % (s.get("first_fail_msg") or "")[:200].replace("\n", " "))
            print("     → 字节墙上界落在 %s MiB 之间" % s["ceiling_mib_range"])
        # 空格能否触到窗口
        if s.get("max_ok_tokens"):
            print("     空格臂最大 token 仅窗口的 %.1f%%，**探不到 token 窗口**"
                  % (s["max_ok_tokens"] * 100.0 / 1048576))
        print()

    dur = round(time.time() - t_all, 1)
    out = {"meta": {"suite": "纯空格梯度 · 请求体字节墙",
                    "gateway": args.gateway, "path": path, "model": args.model,
                    "channels": args.channels, "mibs": mibs,
                    "started_at": time.strftime("%Y-%m-%d %H:%M:%S",
                                                time.localtime(t_all)),
                    "duration_s": dur, "key": "<masked>"},
           "summary": summary, "rows": rows_all}
    out_path = args.out or str(ROOT / "reports" /
                               ("_space_body_ceiling_%s.json" % "_".join(args.channels)))
    Path(out_path).parent.mkdir(parents=True, exist_ok=True)
    Path(out_path).write_text(json.dumps(out, ensure_ascii=False, indent=2),
                              encoding="utf-8")
    print("=" * 78)
    print("汇总（%.1fs）" % dur)
    for ch, s in summary.items():
        print("  渠道 %-4s 最大成功 %s MiB / 首个失败 %s MiB → 墙在 %s MiB"
              % (ch, s.get("max_ok_mib"), s.get("first_fail_mib"),
                 s.get("ceiling_mib_range")))
    print("\n落盘 %s" % out_path)
    return 0


if __name__ == "__main__":
    sys.exit(main())
