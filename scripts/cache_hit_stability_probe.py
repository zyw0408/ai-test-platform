#!/usr/bin/env python3
# -*- coding: utf-8 -*-
r"""
prefix cache 命中率稳定性探针（定渠道 / 多场景 / 两种时序）

用途
====
复测「长 system 前缀 → 同一请求体 → 缓存命中不稳定」问题：
  给定渠道 + 模型 + 场景，测出两组命中率

  阶段 A  pairs   —— 20 轮「全新前缀冷写 → 紧接一次完全相同的读」
                    每轮换一个**全新随机前缀**（真正冷启动），读轮 cached_tokens>0 记为命中。
                    这一阶段回答：「写完立刻再问，缓存还在不在？」
  阶段 B  repeat  —— 1 个固定前缀，连续发 N 次
                    从第 2 次起 cached_tokens>0 记为命中。
                    这一阶段回答：「反复问同一件事，缓存命中稳不稳？」

  两阶段的差别是**关键**：A 每轮都是冷写（考验写入是否落地能被紧接着的请求读到），
  B 是一次冷写后反复读（考验读请求是否稳定落到持有该缓存的节点）。
  同一渠道 A=0/20 而 B=12/20 的形态，指向「缓存写入没落地 / 读请求随机路由到不同副本」，
  而不是「缓存功能整体不可用」。

请求构造
========
  协议：OpenAI Chat（/v1/chat/completions），非流式（usage 最稳，避免流式计量缺失）
  前缀：长 system 消息，长度由 --prefix-tokens 控制（默认 7300）
  三场景：
    text   纯文本：system(长前缀) + user 短问句
    image  多模态：system(长前缀) + user[text, image_url(data:image/png;base64)]
    tool   工具调用：system(长前缀) + tools[固定 schema] + user 触发工具
  同一 (渠道, 场景) 内除前缀 nonce 外，其余字节完全一致。

渠道钉住
========
  sk-xxx-<渠道号> 后缀（NewAPI Token Pin），复用 pindu_cache_write_test.pinned_key()。
  凭据走 site_creds（环境变量 → 注册表 → .secrets/sites.env），全程不打印不落盘。

用法
====
  python scripts/cache_hit_stability_probe.py --dry-run
  python scripts/cache_hit_stability_probe.py --channels 513,531,537 \
      --model deepseek-v4.1-flash-1214 --scenarios text,image,tool \
      --prefix-tokens 7300 --pairs 20 --repeat 20 --out temp/cache_hit_513_531_537.json
  python scripts/cache_hit_stability_probe.py --self-test        # 离线，不发请求

判定口径
========
  · 命中 := prompt_tokens_details.cached_tokens > 0（chat 协议语义）
  · 冷写轮 cached_tokens 应为 0；若冷写轮就命中，说明前缀撞上了历史缓存（报 warn）
  · 单元首个请求非 200 → 该单元标记 unsupported/error 并跳过，**不判 0% 命中**
    （图片场景最容易撞这条：上游不支持视觉时 400，全 0 是假象）
"""
from __future__ import annotations

import argparse
import base64
import json
import os
import sys
import time
import zlib
import struct
from typing import Any, Dict, List, Optional

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
sys.stdout.reconfigure(encoding="utf-8")

import pindu_cache_write_test as T  # noqa: E402
import site_creds  # noqa: E402

DEFAULT_MODEL = "deepseek-v4.1-flash-1214"
DEFAULT_PREFIX_TOKENS = 7300
DEFAULT_PAIRS = 20
DEFAULT_REPEAT = 20
DEFAULT_MAX_OUT = 16

SCENARIOS = ("text", "image", "tool")


# --------------------------------------------------------------------- 素材
def _png_b64(w: int = 96, h: int = 96, rgb=(220, 40, 40)) -> str:
    """生成纯色 PNG（纯标准库），避免外部依赖与网络取图。"""
    raw = b"".join(b"\x00" + bytes(rgb) * w for _ in range(h))

    def chunk(tag: bytes, data: bytes) -> bytes:
        return (struct.pack(">I", len(data)) + tag + data
                + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF))

    ihdr = struct.pack(">IIBBBBB", w, h, 8, 2, 0, 0, 0)
    png = (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", ihdr)
           + chunk(b"IDAT", zlib.compress(raw, 9)) + chunk(b"IEND", b""))
    return base64.b64encode(png).decode("ascii")


TOOL_SCHEMA = [{
    "type": "function",
    "function": {
        "name": "get_weather",
        "description": "查询指定城市的实时天气",
        "parameters": {
            "type": "object",
            "properties": {
                "city": {"type": "string", "description": "城市名，如 北京"},
                "unit": {"type": "string", "enum": ["celsius", "fahrenheit"]},
            },
            "required": ["city"],
        },
    },
}]


def build_payload(scenario: str, sys_text: str, model: str, max_out: int) -> Dict[str, Any]:
    """构造一个（除前缀 nonce 外）字节稳定的请求体。"""
    payload: Dict[str, Any] = {
        "model": model,
        "max_tokens": max_out,
        "temperature": 0,
        "stream": False,
    }
    if scenario == "text":
        payload["messages"] = [
            {"role": "system", "content": sys_text},
            {"role": "user", "content": "Reply with the single word OK."},
        ]
    elif scenario == "image":
        payload["messages"] = [
            {"role": "system", "content": sys_text},
            {"role": "user", "content": [
                {"type": "text", "text": "What is the dominant color of this image? One word."},
                {"type": "image_url",
                 "image_url": {"url": "data:image/png;base64," + _png_b64()}},
            ]},
        ]
    elif scenario == "tool":
        payload["messages"] = [
            {"role": "system", "content": sys_text},
            {"role": "user", "content": "Use the tool to get the weather in Beijing."},
        ]
        payload["tools"] = TOOL_SCHEMA
        payload["tool_choice"] = "auto"
    else:
        raise ValueError("未知场景 %r" % scenario)
    return payload


# --------------------------------------------------------------------- 单发
def one_request(channel: int, key: str, payload: Dict[str, Any], model: str) -> Dict[str, Any]:
    url = "%s/v1/chat/completions" % T.GATEWAY
    headers = {"Content-Type": "application/json", "Authorization": "Bearer __KEY__"}
    res = T.send(url, headers, payload, key)
    usage, src = T.usage_of("chat", False, res)
    cv = T.cache_view("chat", usage)
    rid = T.pick_hdr(res.get("headers"), "X-Oneapi-Request-Id") or T.pick_hdr(
        res.get("headers"), "X-Request-Id")
    parsed = res.get("parsed") or {}
    err = ""
    if isinstance(parsed, dict):
        e = parsed.get("error")
        if isinstance(e, dict):
            err = str(e.get("message") or "")[:300]
        elif isinstance(e, str):
            err = e[:300]
    return {
        "channel": channel,
        "status": res.get("status_code"),
        "cached_tokens": cv["read"],
        "prompt_tokens": cv["prompt"],
        "write_tokens": cv["write"],
        "output_tokens": cv["output"],
        "hit_rate": cv["hit_rate"],
        "usage_source": src,
        "request_id": rid,
        "model_returned": parsed.get("model") if isinstance(parsed, dict) else None,
        "elapsed_ms": res.get("elapsed_ms"),
        "error": (res.get("error") or "") + (" | " + err if err else ""),
    }


def cell_supported(rec: Dict[str, Any]) -> bool:
    return rec.get("status") == 200


# --------------------------------------------------------------------- 编排
def run_cell(channel: int, key: str, scenario: str, model: str, args) -> Dict[str, Any]:
    """一个 (渠道 × 场景) 单元：先 pairs 再 repeat，两者各用独立前缀。"""
    cell: Dict[str, Any] = {
        "channel": channel, "scenario": scenario, "status": "ok",
        "pairs": {"rounds": [], "hit": 0, "total": 0},
        "repeat": {"records": [], "hit": 0, "total": 0},
        "warn": [],
    }

    if "pairs" in args.phase:
        for r in range(1, args.pairs + 1):
            sys_text = T.make_prefix("pairs-%s-%s-%s" % (channel, scenario, r),
                                     target_tokens=args.prefix_tokens)
            payload = build_payload(scenario, sys_text, model, args.max_out)
            cold = one_request(channel, key, payload, model)
            if not cell_supported(cold):
                cell["status"] = "unsupported-or-error"
                cell["reason"] = cold.get("error") or ("HTTP %s" % cold.get("status"))
                cell["pairs"]["rounds"].append({"round": r, "cold": cold})
                break
            time.sleep(args.gap_ms / 1000.0)
            warm = one_request(channel, key, payload, model)
            cell["pairs"]["rounds"].append({"round": r, "cold": cold, "warm": warm})
            cell["pairs"]["total"] += 1
            if warm.get("cached_tokens", 0) > 0:
                cell["pairs"]["hit"] += 1
            if cold.get("cached_tokens", 0) > 0:
                cell["warn"].append("第 %d 轮冷写即命中 cached=%s（前缀可能撞历史缓存）"
                                    % (r, cold.get("cached_tokens")))
            if args.gap_ms:
                time.sleep(args.gap_ms / 1000.0)

    if "repeat" in args.phase and cell["status"] == "ok":
        sys_text = T.make_prefix("repeat-%s-%s" % (channel, scenario),
                                 target_tokens=args.prefix_tokens)
        payload = build_payload(scenario, sys_text, model, args.max_out)
        for i in range(1, args.repeat + 1):
            rec = one_request(channel, key, payload, model)
            if i == 1 and not cell_supported(rec):
                cell["status"] = "unsupported-or-error"
                cell["reason"] = rec.get("error") or ("HTTP %s" % rec.get("status"))
                cell["repeat"]["records"].append({"i": i, **rec})
                break
            cell["repeat"]["records"].append({"i": i, **rec})
            if i >= 2:
                cell["repeat"]["total"] += 1
                if rec.get("cached_tokens", 0) > 0:
                    cell["repeat"]["hit"] += 1
            if args.gap_ms:
                time.sleep(args.gap_ms / 1000.0)

    for phase in ("pairs", "repeat"):
        tot = cell[phase]["total"]
        hit = cell[phase]["hit"]
        cell[phase]["hit_rate"] = round(hit / tot * 100, 1) if tot else None
    return cell


def summarise(cells: List[Dict[str, Any]]) -> str:
    lines = []
    head = ("%-6s %-6s %-22s %-10s %-10s %s"
            % ("渠道", "场景", "状态", "pairs命中", "repeat命中", "备注"))
    lines.append(head)
    lines.append("-" * len(head))
    for c in cells:
        p, r = c["pairs"], c["repeat"]
        ph = "-" if p["hit_rate"] is None else "%d/%d %s%%" % (p["hit"], p["total"], p["hit_rate"])
        rh = "-" if r["hit_rate"] is None else "%d/%d %s%%" % (r["hit"], r["total"], r["hit_rate"])
        note = c["status"] if c["status"] != "ok" else ("; ".join(c["warn"])[:40] or "")
        lines.append("%-6s %-6s %-22s %-10s %-10s %s"
                     % (c["channel"], c["scenario"], c["status"], ph, rh, note))
    return "\n".join(lines)


# --------------------------------------------------------------------- 离线自检
def self_test() -> int:
    ok = True
    for sc in SCENARIOS:
        p = build_payload(sc, "PREFIX", "m", 16)
        blob = json.dumps(p, ensure_ascii=False)
        assert "PREFIX" in blob, sc
        print("[ok] %-6s payload %d bytes, keys=%s" % (sc, len(blob.encode()), sorted(p)))
    big = T.make_prefix("probe", target_tokens=DEFAULT_PREFIX_TOKENS)
    print("[ok] 7300-token 前缀字符数 = %d，词数 = %d"
          % (len(big), len(big.split())))
    print("[ok] 图片 base64 长度 = %d" % len(_png_b64()))
    print("[ok] pinned_key('sk-abc', 513) = %s" % T.pinned_key("sk-abc", 513))
    return 0 if ok else 1


# --------------------------------------------------------------------- main
def main() -> int:
    ap = argparse.ArgumentParser(description="prefix cache 命中率稳定性探针")
    ap.add_argument("--channels", default=None, help="渠道号，逗号分隔，如 513,531,537")
    ap.add_argument("--model", default=DEFAULT_MODEL)
    ap.add_argument("--scenarios", default=",".join(SCENARIOS),
                    help="场景，逗号分隔，可选 text,image,tool")
    ap.add_argument("--prefix-tokens", type=int, default=DEFAULT_PREFIX_TOKENS)
    ap.add_argument("--pairs", type=int, default=DEFAULT_PAIRS)
    ap.add_argument("--repeat", type=int, default=DEFAULT_REPEAT)
    ap.add_argument("--phase", default="pairs,repeat", help="pairs / repeat / pairs,repeat")
    ap.add_argument("--max-out", type=int, default=DEFAULT_MAX_OUT)
    ap.add_argument("--gap-ms", type=int, default=0, help="每请求间休眠毫秒（默认 0）")
    ap.add_argument("--out", default=None, help="结果 JSON 路径")
    ap.add_argument("--dry-run", action="store_true", help="只打印计划，不发请求")
    ap.add_argument("--self-test", action="store_true", help="离线自检，不发请求")
    args = ap.parse_args()

    if args.self_test:
        return self_test()

    if not args.channels:
        raise SystemExit("缺少 --channels（渠道号，逗号分隔）")

    channels = [int(x) for x in str(args.channels).replace(";", ",").split(",") if x.strip()]
    scenarios = [x.strip() for x in args.scenarios.split(",") if x.strip()]
    bad = [s for s in scenarios if s not in SCENARIOS]
    if bad:
        raise SystemExit("未知场景：%s（可选 %s）" % (bad, SCENARIOS))
    phases = [x.strip() for x in args.phase.split(",") if x.strip()]
    if any(p not in ("pairs", "repeat") for p in phases):
        raise SystemExit("--phase 只能是 pairs / repeat / pairs,repeat")

    per_cell = (args.pairs * 2 if "pairs" in phases else 0) + (
        args.repeat if "repeat" in phases else 0)
    total = per_cell * len(channels) * len(scenarios)
    print("=" * 78)
    print("prefix cache 命中率稳定性探针")
    print("  网关     : %s" % T.GATEWAY)
    print("  渠道     : %s" % ", ".join(map(str, channels)))
    print("  模型     : %s" % args.model)
    print("  场景     : %s" % ", ".join(scenarios))
    print("  前缀长度 : 目标 %d token（system 消息）" % args.prefix_tokens)
    print("  阶段     : %s（pairs=%d 轮，repeat=%d 次）"
          % (",".join(phases), args.pairs, args.repeat))
    print("  请求预算 : %d 次（%d 单元 × %d）" % (total, len(channels) * len(scenarios), per_cell))
    print("=" * 78)

    if args.dry_run:
        for ch in channels:
            for sc in scenarios:
                print("  [PLAN] 渠道 %-5s 场景 %-6s pairs=%d repeat=%d"
                      % (ch, sc, args.pairs if "pairs" in phases else 0,
                         args.repeat if "repeat" in phases else 0))
        print("[DRY-RUN] 未发送任何请求。")
        return 0

    raw_key = T.get_relay_key()
    if not raw_key:
        print("[ERROR] 未取到测试令牌（PINDU_CN_TOKEN）", file=sys.stderr)
        return 2

    started = time.strftime("%Y-%m-%dT%H:%M:%S")
    cells: List[Dict[str, Any]] = []
    for ch in channels:
        key = T.pinned_key(raw_key, ch)
        for sc in scenarios:
            print("\n>>> 渠道 %s / 场景 %s 开始" % (ch, sc))
            t0 = time.time()
            cell = run_cell(ch, key, sc, args.model, args)
            cell["duration_s"] = round(time.time() - t0, 1)
            cells.append(cell)
            p, r = cell["pairs"], cell["repeat"]
            print("    pairs %s/%s | repeat %s/%s | %.1fs | %s"
                  % (p["hit"], p["total"], r["hit"], r["total"],
                     cell["duration_s"], cell["status"]))

    result = {
        "meta": {
            "gateway": T.GATEWAY, "channels": channels, "model": args.model,
            "scenarios": scenarios, "prefix_tokens": args.prefix_tokens,
            "pairs": args.pairs, "repeat": args.repeat, "phases": phases,
            "max_out": args.max_out, "gap_ms": args.gap_ms,
            "started_at": started, "finished_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
        },
        "cells": cells,
    }
    print("\n" + "=" * 78)
    print(summarise(cells))
    print("=" * 78)
    if args.out:
        os.makedirs(os.path.dirname(os.path.abspath(args.out)), exist_ok=True)
        with open(args.out, "w", encoding="utf-8") as f:
            json.dump(result, f, ensure_ascii=False, indent=2)
        print("结果已写入 %s" % args.out)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
