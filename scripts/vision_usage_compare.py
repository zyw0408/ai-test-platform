#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""
功能描述: 视觉请求 token 计量探针 —— 单图双渠道对比 + 分辨率/字节矩阵。

两种模式:
  1) 默认（单图双渠道）: --channels 252,316 一次一张图，判定各渠道解析 token 是否一致。
  2) 矩阵模式: 加 --matrix，按"正方形分辨率阶梯 + 同分辨率不同字节 + 非正方形"逐变体各发一次，
     用于观察 prompt_tokens 随像素尺寸如何变化，以及是否与压缩后字节数无关。

凭据:
    只从环境变量 NEWAPI_ADMIN_KEY / NEWAPI_ADMIN_TOKEN / NEWAPI_KEY 读取（Windows 回退注册表与
    .secrets/sites.env 的 PINDU_CN_PAT），任何分支都不回显 Key。
    渠道穿透用 NewAPI 的 Key 后缀 Pin 机制: sk-<adminBody>-<channel>。

用法:
    # 单图双渠道
    python scripts/vision_usage_compare.py --channels 252,316 --model glm-5.3-flash --image-size 512

    # 分辨率/字节矩阵（两渠道 × 6 变体 = 12 请求）
    python scripts/vision_usage_compare.py --channels 252,316 --model glm-5.3-flash --matrix
"""

from __future__ import annotations

import argparse
import base64
import json
import os
import random
import re
import struct
import sys
import time
import urllib.error
import urllib.request
import zlib
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


# ---------------------------------------------------------------- 凭据

def _candidates() -> list[tuple[str, str]]:
    """按优先级收集候选凭据：(来源, 值)。只保留形如 sk- 的推理 Key，PAT 之类会 401。"""
    out: list[tuple[str, str]] = []
    for name in ("NEWAPI_ADMIN_KEY", "NEWAPI_ADMIN_TOKEN", "NEWAPI_KEY", "API_KEY"):
        v = os.getenv(name, "").strip()
        if v:
            out.append((f"env:{name}", v))
    if sys.platform == "win32":
        try:
            import winreg

            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, "Environment") as k:
                for name in ("NEWAPI_ADMIN_KEY", "NEWAPI_KEY"):
                    try:
                        v = str(winreg.QueryValueEx(k, name)[0]).strip()
                    except OSError:
                        continue
                    if v:
                        out.append((f"registry:{name}", v))
        except OSError:
            pass
    env_file = ROOT / ".secrets" / "sites.env"
    if env_file.exists():
        for line in env_file.read_text(encoding="utf-8", errors="ignore").splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, _, v = line.partition("=")
            v = v.strip()
            if v and k.strip() in ("NEWAPI_ADMIN_KEY", "PINDU_CN_TOKEN"):
                out.append((f"sites.env:{k.strip()}", v))
    return out


def load_admin_key() -> str:
    cands = _candidates()
    for src, v in cands:
        if v.startswith("sk-"):
            print(f"[probe] key source = {src} (len={len(v)})")
            return v
    seen = ", ".join(f"{s}(len={len(v)})" for s, v in cands) or "无"
    raise SystemExit(
        "未找到形如 sk- 的推理 Key（已排除 PAT 形态）。候选: " + seen +
        "；请设置环境变量 NEWAPI_ADMIN_KEY=sk-... 后重试。")


def pin_key(admin_key: str, channel: int) -> str:
    body = re.sub(r"-\d+$", "", admin_key.strip())
    return f"{body}-{channel}"


# ---------------------------------------------------------------- 图片

def build_png(w: int, h: int, rgb: tuple[int, int, int] = (30, 90, 200),
              noise: bool = False, seed: int = 42) -> bytes:
    """手写 24-bit PNG。noise=True 生成逐像素随机图（几乎不可压缩），用于对比"分辨率相同、字节差极大"。"""
    rnd = random.Random(seed)
    rows = []
    for _ in range(h):
        if noise:
            px = bytes(rnd.getrandbits(8) for _ in range(w * 3))
        else:
            px = bytes(rgb) * w
        rows.append(b"\x00" + px)
    raw = b"".join(rows)

    def chunk(tag: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF)

    ihdr = struct.pack(">IIBBBBB", w, h, 8, 2, 0, 0, 0)
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", ihdr)
            + chunk(b"IDAT", zlib.compress(raw, 9)) + chunk(b"IEND", b""))


def data_uri_of(png: bytes) -> str:
    return "data:image/png;base64," + base64.b64encode(png).decode("ascii")


# ---------------------------------------------------------------- 请求

def call(url: str, key: str, model: str, uri: str, prompt: str,
         max_tokens: int, timeout: int) -> dict:
    payload = {
        "model": model,
        "messages": [{
            "role": "user",
            "content": [
                {"type": "text", "text": prompt},
                {"type": "image_url", "image_url": {"url": uri}},
            ],
        }],
        "max_tokens": max_tokens,
        "stream": False,
    }
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        f"{url.rstrip('/')}/v1/chat/completions",
        data=body,
        headers={"Content-Type": "application/json",
                 "Authorization": f"Bearer {key}",
                 "Accept": "application/json"},
        method="POST",
    )
    started = time.time()
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", "replace")
            code = resp.status
    except urllib.error.HTTPError as e:
        raw = e.read().decode("utf-8", "replace")
        code = e.code
    except Exception as e:  # noqa: BLE001
        return {"http_status": None, "error": f"{type(e).__name__}: {e}",
                "elapsed_ms": int((time.time() - started) * 1000)}
    elapsed = int((time.time() - started) * 1000)
    out: dict = {"http_status": code, "elapsed_ms": elapsed,
                 "req_bytes": len(body)}
    try:
        data = json.loads(raw)
    except Exception:
        out["raw_head"] = raw[:400]
        return out
    out["usage"] = data.get("usage")
    out["model_returned"] = data.get("model")
    try:
        out["answer"] = (data["choices"][0]["message"]["content"] or "")[:120]
    except Exception:
        out["error_body"] = {k: data.get(k) for k in ("error", "message", "code")}
    return out


# ---------------------------------------------------------------- 变体

def build_variants(sizes: list[int], noise_size: int, rect: str) -> list[dict]:
    variants = []
    for s in sizes:
        variants.append({"name": f"sq{s}", "w": s, "h": s,
                         "png": build_png(s, s), "kind": "正方形纯色"})
    variants.append({"name": f"noise{noise_size}", "w": noise_size, "h": noise_size,
                     "png": build_png(noise_size, noise_size, noise=True), "kind": "正方形随机噪点"})
    if rect:
        rw, rh = (int(x) for x in rect.lower().split("x"))
        variants.append({"name": f"rect{rw}x{rh}", "w": rw, "h": rh,
                         "png": build_png(rw, rh), "kind": "非正方形纯色"})
    for v in variants:
        v["png_bytes"] = len(v["png"])
        v["uri"] = data_uri_of(v["png"])
        v["uri_bytes"] = len(v["uri"])
    return variants


def main() -> int:
    ap = argparse.ArgumentParser(description="视觉请求 token 计量探针（单图 / 矩阵）")
    ap.add_argument("--channels", required=True, help="逗号分隔渠道号，如 252,316")
    ap.add_argument("--model", required=True)
    ap.add_argument("--url", default="https://pinducloud.com.cn")
    ap.add_argument("--image-size", type=int, default=512, help="单图模式尺寸（正方形边长）")
    ap.add_argument("--matrix", action="store_true", help="启用分辨率/字节矩阵")
    ap.add_argument("--sizes", default="256,512,1024,2048", help="矩阵：正方形边长阶梯")
    ap.add_argument("--noise-size", type=int, default=256, help="矩阵：随机噪点图边长（与纯色同尺寸比字节）")
    ap.add_argument("--rect", default="1024x512", help="矩阵：非正方形尺寸，写 none 关闭")
    ap.add_argument("--prompt", default="用一句话描述这张图片")
    ap.add_argument("--max-tokens", type=int, default=16)
    ap.add_argument("--timeout", type=int, default=180)
    ap.add_argument("--out", default="", help="可选：完整结果写入 JSON")
    args = ap.parse_args()

    channels = [int(c.strip()) for c in args.channels.split(",") if c.strip()]
    admin = load_admin_key()

    if args.matrix:
        sizes = [int(s) for s in args.sizes.split(",") if s.strip()]
        rect = "" if args.rect.lower() in ("none", "-", "") else args.rect
        variants = build_variants(sizes, args.noise_size, rect)
    else:
        png = build_png(args.image_size, args.image_size)
        variants = [{"name": f"sq{args.image_size}", "w": args.image_size, "h": args.image_size,
                     "kind": "正方形纯色", "png": png, "png_bytes": len(png),
                     "uri": data_uri_of(png), "uri_bytes": len(data_uri_of(png))}]

    print(f"[probe] gateway={args.url} model={args.model} channels={channels} "
          f"variants={len(variants)} requests={len(variants) * len(channels)}")
    for v in variants:
        print(f"  variant {v['name']:<14} {v['w']}x{v['h']:<5} png={v['png_bytes']:>7}B "
              f"uri={v['uri_bytes']:>8}B  ({v['kind']})")

    results = []
    for ch in channels:
        key = pin_key(admin, ch)
        print(f"\n--- channel {ch} ---")
        for v in variants:
            res = call(args.url, key, args.model, v["uri"], args.prompt, args.max_tokens, args.timeout)
            res.update({"channel": ch, "variant": v["name"], "w": v["w"], "h": v["h"],
                        "png_bytes": v["png_bytes"], "req_bytes": res.get("req_bytes")})
            results.append(res)
            u = res.get("usage") or {}
            print(f"  {v['name']:<14} http={res.get('http_status')} "
                  f"prompt={u.get('prompt_tokens')} completion={u.get('completion_tokens')} "
                  f"total={u.get('total_tokens')} {res.get('elapsed_ms')}ms")

    # ---------------- 汇总
    print("\n=== token 汇总 ===")
    header = f"{'variant':<14}{'size':<11}{'png_B':>8}" + "".join(
        f"{('ch' + str(c)):>16}" for c in channels)
    print(header)
    print("-" * len(header))
    per_variant: dict[str, dict[int, int | None]] = {}
    for v in variants:
        row = f"{v['name']:<14}{str(v['w']) + 'x' + str(v['h']):<11}{v['png_bytes']:>8}"
        per_variant[v["name"]] = {}
        for ch in channels:
            hit = next((r for r in results if r["channel"] == ch and r["variant"] == v["name"]), None)
            pt = ((hit or {}).get("usage") or {}).get("prompt_tokens")
            per_variant[v["name"]][ch] = pt
            row += f"{('-' if pt is None else pt):>16}"
        print(row)

    print("\n=== 跨渠道一致性 ===")
    for name, m in per_variant.items():
        vals = [x for x in m.values() if x is not None]
        if len(vals) == len(m):
            print(f"  {name:<14} {'SAME' if len(set(vals)) == 1 else 'DIFF'}  {m}")
        else:
            print(f"  {name:<14} INCOMPLETE  {m}")

    print("\n=== 像素-字节- token 关系（取首个渠道） ===")
    for v in variants:
        hit = next((r for r in results if r["channel"] == channels[0] and r["variant"] == v["name"]), None)
        pt = ((hit or {}).get("usage") or {}).get("prompt_tokens")
        px = v["w"] * v["h"]
        print(f"  {v['name']:<14} pixels={px:>9} png={v['png_bytes']:>8}B prompt_tokens={pt}")

    if args.out:
        Path(args.out).write_text(json.dumps(results, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"[probe] 明细写入 {args.out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
