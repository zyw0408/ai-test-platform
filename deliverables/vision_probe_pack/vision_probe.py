#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""
vision_probe.py —— 视觉请求 token 计量探针（自包含，仅标准库）

用途
    1) 现场生成不同尺寸 / 不同像素 / 不同压缩率(b64 体积) 的图片；
    2) 打包成可直接发送的 JSON（图片以 base64 data URI 内嵌），便于 curl / Postman / 任意客户端复现；
    3) 对该批 payload 逐渠道发送，汇总并比对 prompt_tokens。

三种运行方式
    # 只打包：生成 images/ payloads/ manifest.json，不发任何请求
    python vision_probe.py --emit-pack .

    # 只发送：用已打包的 payload 逐个打渠道，看 token
    python vision_probe.py --send-pack . --channels 252,481 --model glm-5.3-flash

    # 现生成现测（不落盘）
    python vision_probe.py --channels 252,481 --model glm-5.3-flash --matrix

    # 发送任意外部 JSON 请求体
    python vision_probe.py --send-json payloads/sq512.json --channels 252 --model glm-5.3-flash

凭据（任一渠道都需要管理员 Key，渠道号靠后缀 Pin 穿透）
    优先级：环境变量 NEWAPI_ADMIN_KEY → Windows 注册表 HKCU\\Environment → ./.secrets/sites.env
    只接受 sk- 开头的推理 Key；PAT 形态会 401，脚本直接拒绝并列出候选，不猜。
    Key 永不回显，只打印来源与长度。

渠道穿透
    NewAPI 的 Key Pin 机制：sk-<adminBody>-<channel>
    例：管理员 Key sk-abcd...，渠道 252 → sk-abcd...-252
"""

from __future__ import annotations

import argparse
import base64
import hashlib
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

HERE = Path(__file__).resolve().parent


# ==================================================================== 凭据

def _candidates() -> list[tuple[str, str]]:
    """按优先级收集候选凭据 (来源, 值)。"""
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
    for env_file in (HERE / ".secrets" / "sites.env", HERE.parent / ".secrets" / "sites.env"):
        if not env_file.exists():
            continue
        for line in env_file.read_text(encoding="utf-8", errors="ignore").splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, _, v = line.partition("=")
            k, v = k.strip(), v.strip()
            if v and k in ("NEWAPI_ADMIN_KEY", "NEWAPI_KEY", "PINDU_CN_TOKEN"):
                out.append((f"{env_file.name}:{k}", v))
    return out


def load_admin_key() -> str:
    cands = _candidates()
    for src, v in cands:
        if v.startswith("sk-"):
            print(f"[key ] source={src} len={len(v)}")
            return v
    seen = ", ".join(f"{s}(len={len(v)})" for s, v in cands) or "无"
    raise SystemExit(f"[key ] 未找到 sk- 形态的推理 Key。候选: {seen}\n"
                     f"       请设置 NEWAPI_ADMIN_KEY=sk-... 后重试（PAT 形态会 401）")


def pin_key(admin_key: str, channel: int) -> str:
    return f"{re.sub(r'-\\d+$', '', admin_key.strip())}-{channel}"


# ==================================================================== 图片

def build_png(w: int, h: int, rgb: tuple[int, int, int] = (30, 90, 200),
              noise: bool = False, seed: int = 42, level: int = 9) -> bytes:
    """手写 24-bit RGB PNG，无第三方依赖。

    noise=False → 纯色，可被 DEFLATE 压到极小（几百字节）
    noise=True  → 逐像素随机，几乎不可压缩（体积 ≈ 3×w×h）
    level       → zlib 压缩级别 0..9；同图不同 level 得到"像素相同、字节不同"的对照
    """
    rnd = random.Random(seed)
    rows = []
    for _ in range(h):
        px = bytes(rnd.getrandbits(8) for _ in range(w * 3)) if noise else bytes(rgb) * w
        rows.append(b"\x00" + px)          # 每行前缀 filter=0(None)
    raw = b"".join(rows)

    def chunk(tag: bytes, data: bytes) -> bytes:
        return (struct.pack(">I", len(data)) + tag + data
                + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF))

    ihdr = struct.pack(">IIBBBBB", w, h, 8, 2, 0, 0, 0)   # 8bit, colortype=2(RGB)
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", ihdr)
            + chunk(b"IDAT", zlib.compress(raw, level)) + chunk(b"IEND", b""))


def data_uri_of(png: bytes) -> str:
    return "data:image/png;base64," + base64.b64encode(png).decode("ascii")


# ==================================================================== 变体

def build_variants(sizes: list[int], rect: str, noise_size: int,
                   levels: list[int]) -> list[dict]:
    """构造变体清单。每个变体 = 一张图 + 元数据（像素、png 字节、b64 字节、sha256）。"""
    variants: list[dict] = []

    def add(name: str, w: int, h: int, png: bytes, kind: str) -> None:
        uri = data_uri_of(png)
        variants.append({
            "name": name, "w": w, "h": h, "pixels": w * h, "kind": kind,
            "png_bytes": len(png), "b64_bytes": len(uri), "sha256": hashlib.sha256(png).hexdigest()[:16],
            "png": png, "uri": uri,
        })

    # 1) 正方形分辨率阶梯（像素 ×4 递增）
    for s in sizes:
        add(f"sq{s}", s, s, build_png(s, s), "正方形纯色")

    # 2) 同尺寸不同压缩率：像素完全相同，b64 体积差一个量级
    base = sizes[0]
    for lv in levels:
        if lv == 9 and base in sizes:
            continue                        # sq<base> 已由阶梯覆盖
        add(f"sq{base}_z{lv}", base, base, build_png(base, base, level=lv), f"正方形纯色 zlib={lv}")

    # 3) 同尺寸不同字节极端对照：随机噪点（几乎不可压缩）
    if noise_size > 0:
        add(f"noise{noise_size}", noise_size, noise_size,
            build_png(noise_size, noise_size, noise=True), "正方形随机噪点")

    # 4) 非正方形：面积相同 / 形状不同，检验是否按面积计费
    if rect:
        rw, rh = (int(x) for x in rect.lower().split("x"))
        add(f"rect{rw}x{rh}", rw, rh, build_png(rw, rh), "非正方形纯色")

    return variants


def payload_of(model: str, uri: str, prompt: str, max_tokens: int) -> dict:
    """标准 OpenAI 视觉请求体，图片以 base64 data URI 内嵌。"""
    return {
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


# ==================================================================== 打包

def emit_pack(out_dir: Path, variants: list[dict], model: str, prompt: str,
              max_tokens: int, url: str) -> Path:
    img_dir, pay_dir = out_dir / "images", out_dir / "payloads"
    img_dir.mkdir(parents=True, exist_ok=True)
    pay_dir.mkdir(parents=True, exist_ok=True)

    manifest = []
    for v in variants:
        (img_dir / f"{v['name']}.png").write_bytes(v["png"])
        body = payload_of(model, v["uri"], prompt, max_tokens)
        raw = json.dumps(body, ensure_ascii=False, indent=2)
        (pay_dir / f"{v['name']}.json").write_text(raw, encoding="utf-8")
        manifest.append({
            "variant": v["name"], "w": v["w"], "h": v["h"], "pixels": v["pixels"],
            "kind": v["kind"], "png_bytes": v["png_bytes"], "b64_bytes": v["b64_bytes"],
            "json_bytes": len(raw), "sha256_16": v["sha256"],
            "image": f"images/{v['name']}.png", "payload": f"payloads/{v['name']}.json",
        })

    doc = {
        "generated_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        "gateway": url, "model": model, "prompt": prompt, "max_tokens": max_tokens,
        "count": len(manifest), "variants": manifest,
    }
    (out_dir / "manifest.json").write_text(
        json.dumps(doc, ensure_ascii=False, indent=2), encoding="utf-8")
    return out_dir / "manifest.json"


# ==================================================================== 发送

def call(url: str, key: str, body: dict, timeout: int) -> dict:
    raw_body = json.dumps(body, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        f"{url.rstrip('/')}/v1/chat/completions", data=raw_body,
        headers={"Content-Type": "application/json",
                 "Authorization": f"Bearer {key}",
                 "Accept": "application/json"},
        method="POST")
    started = time.time()
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw, code = resp.read().decode("utf-8", "replace"), resp.status
    except urllib.error.HTTPError as e:
        raw, code = e.read().decode("utf-8", "replace"), e.code
    except Exception as e:                      # noqa: BLE001
        return {"http_status": None, "error": f"{type(e).__name__}: {e}",
                "elapsed_ms": int((time.time() - started) * 1000)}
    out: dict = {"http_status": code, "req_bytes": len(raw_body),
                 "elapsed_ms": int((time.time() - started) * 1000)}
    try:
        data = json.loads(raw)
    except Exception:
        out["raw_head"] = raw[:400]
        return out
    out["usage"] = data.get("usage")
    out["model_returned"] = data.get("model")
    try:
        out["answer"] = (data["choices"][0]["message"]["content"] or "")[:100]
    except Exception:
        out["error_body"] = {k: data.get(k) for k in ("error", "message", "code")}
    return out


def send_all(url: str, channels: list[int], jobs: list[tuple[str, dict]],
             timeout: int, admin: str) -> list[dict]:
    results: list[dict] = []
    for ch in channels:
        key = pin_key(admin, ch)
        print(f"\n--- channel {ch} ---")
        for name, body in jobs:
            res = call(url, key, body, timeout)
            res.update({"channel": ch, "variant": name})
            results.append(res)
            u = res.get("usage") or {}
            print(f"  {name:<16} http={res.get('http_status')!s:<5} "
                  f"prompt={u.get('prompt_tokens')!s:<7} completion={u.get('completion_tokens')!s:<5} "
                  f"total={u.get('total_tokens')!s:<7} {res.get('elapsed_ms')}ms")
    return results


def summarize(variants: list[dict], results: list[dict], channels: list[int]) -> None:
    print("\n=== token 汇总 ===")
    header = f"{'variant':<16}{'size':<12}{'pixels':>9}{'png_B':>9}{'b64_B':>9}" + \
             "".join(f"{'ch' + str(c):>10}" for c in channels)
    print(header)
    print("-" * len(header))
    table: dict[str, dict[int, int | None]] = {}
    for v in variants:
        row = (f"{v['name']:<16}{str(v['w']) + 'x' + str(v['h']):<12}"
               f"{v['pixels']:>9}{v['png_bytes']:>9}{v['b64_bytes']:>9}")
        table[v["name"]] = {}
        for ch in channels:
            hit = next((r for r in results if r["channel"] == ch and r["variant"] == v["name"]), None)
            pt = ((hit or {}).get("usage") or {}).get("prompt_tokens")
            table[v["name"]][ch] = pt
            row += f"{('-' if pt is None else pt):>10}"
        print(row)

    print("\n=== 跨渠道一致性 ===")
    for name, m in table.items():
        vals = [x for x in m.values() if x is not None]
        if len(vals) == len(m):
            print(f"  {name:<16} {'SAME' if len(set(vals)) == 1 else 'DIFF'}  {m}")
        else:
            print(f"  {name:<16} INCOMPLETE  {m}")

    print("\n=== 像素 / 体积 / token 关系（取首个渠道） ===")
    first = channels[0] if channels else None
    for v in variants:
        hit = next((r for r in results if r["channel"] == first and r["variant"] == v["name"]), None)
        pt = ((hit or {}).get("usage") or {}).get("prompt_tokens")
        per_px = f"{pt / v['pixels'] * 1e6:.2f} tok/Mpx" if pt else "-"
        print(f"  {v['name']:<16} px={v['pixels']:>9} png={v['png_bytes']:>8}B "
              f"b64={v['b64_bytes']:>8}B tokens={pt!s:<7} {per_px}")


# ==================================================================== 主流程

def main() -> int:
    ap = argparse.ArgumentParser(description="视觉请求 token 计量探针（可打包 / 可发送）")
    ap.add_argument("--sizes", default="256,512,1024,2048", help="正方形边长阶梯，逗号分隔")
    ap.add_argument("--rect", default="1024x512", help="非正方形尺寸 WxH；none 关闭")
    ap.add_argument("--noise-size", type=int, default=256, help="随机噪点图边长；0 关闭")
    ap.add_argument("--levels", default="1,6,9", help="同尺寸不同压缩率对照，zlib 级别列表")
    ap.add_argument("--model", default="glm-5.3-flash")
    ap.add_argument("--url", default="https://pinducloud.com.cn")
    ap.add_argument("--prompt", default="用一句话描述这张图片")
    ap.add_argument("--max-tokens", type=int, default=16)
    ap.add_argument("--timeout", type=int, default=180)
    ap.add_argument("--channels", default="", help="要发送的渠道号，逗号分隔；留空则不发请求")
    ap.add_argument("--emit-pack", default="", help="只打包：把 images/ payloads/ manifest.json 写到该目录")
    ap.add_argument("--send-pack", default="", help="从该目录读取 payloads/ 逐个发送")
    ap.add_argument("--send-json", default="", help="发送单个外部 JSON 请求体文件")
    ap.add_argument("--out", default="", help="把本次发送结果写入 JSON")
    ap.add_argument("--matrix", action="store_true", help="保留参数（默认行为即矩阵）")
    args = ap.parse_args()

    sizes = [int(s) for s in args.sizes.split(",") if s.strip()]
    levels = [int(s) for s in args.levels.split(",") if s.strip()]
    rect = "" if args.rect.lower() in ("none", "-", "") else args.rect
    channels = [int(c) for c in args.channels.split(",") if c.strip()]

    # ---- 模式 A：只打包
    if args.emit_pack:
        variants = build_variants(sizes, rect, args.noise_size, levels)
        out = Path(args.emit_pack).resolve()
        mf = emit_pack(out, variants, args.model, args.prompt, args.max_tokens, args.url)
        print(f"[pack] {len(variants)} 个变体 → {out}")
        print(f"[pack] manifest: {mf}")
        for v in variants:
            print(f"  {v['name']:<16} {v['w']}x{v['h']:<6} px={v['pixels']:>9} "
                  f"png={v['png_bytes']:>8}B b64={v['b64_bytes']:>8}B  ({v['kind']})")
        if not args.send_pack and not channels:
            return 0

    # ---- 模式 B：从已打包目录发送
    if args.send_pack:
        pack = Path(args.send_pack).resolve()
        mf = json.loads((pack / "manifest.json").read_text(encoding="utf-8"))
        variants, jobs = [], []
        for item in mf["variants"]:
            body = json.loads((pack / item["payload"]).read_text(encoding="utf-8"))
            body["model"] = args.model
            variants.append({"name": item["variant"], "w": item["w"], "h": item["h"],
                             "pixels": item["pixels"], "png_bytes": item["png_bytes"],
                             "b64_bytes": item["b64_bytes"]})
            jobs.append((item["variant"], body))
        print(f"[send] pack={pack} variants={len(variants)} channels={channels}")
    # ---- 模式 C：单个外部 JSON
    elif args.send_json:
        body = json.loads(Path(args.send_json).read_text(encoding="utf-8"))
        body["model"] = args.model
        variants = [{"name": Path(args.send_json).stem, "w": 0, "h": 0, "pixels": 0,
                     "png_bytes": 0, "b64_bytes": 0}]
        jobs = [("json", body)]
        print(f"[send] json={args.send_json} channels={channels}")
    # ---- 模式 D：现生成现测
    else:
        variants = build_variants(sizes, rect, args.noise_size, levels)
        jobs = [(v["name"], payload_of(args.model, v["uri"], args.prompt, args.max_tokens))
                for v in variants]
        print(f"[send] live variants={len(variants)} channels={channels} gateway={args.url}")

    if not channels:
        print("[send] 未指定 --channels，结束（只打包不发送）")
        return 0

    admin = load_admin_key()
    results = send_all(args.url, channels, jobs, args.timeout, admin)
    summarize(variants, results, channels)

    ok = sum(1 for r in results if r.get("http_status") == 200)
    print(f"\n[http] {ok}/{len(results)} 成功 → 退出码")
    if args.out:
        Path(args.out).write_text(json.dumps(results, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"[out ] {args.out}")
    return 0 if ok == len(results) else 1


if __name__ == "__main__":
    sys.exit(main())
