#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""G1 流式时延基线 · 准入补测（原仓库无成体系的时延判定，只有压测脚本里的观测值）

官方性能基线（Kimi-k3 自测指导 v7）：
  TTFT P50 ≤ 8s、TTFT P95 < 30s；TPOT P50 < 30ms、TPOT P95 ≤ 45ms

准入断言（短请求 5 次，取分位）：
  G1-01 TTFT P50 ≤ 8s
  G1-02 TTFT P95 < 30s（且单次不超 60s）
  G1-03 TPOT P50 < 30ms 且 P95 ≤ 45ms

注意：这是"能不能用"的基线，不是容量测试。要压 TPM 走 replay_bench。

    python admission_suite/g1_latency_baseline.py --url <GW>/v1 --model <MODEL> --dry-run
"""

from __future__ import annotations

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from _common import CaseFail, msg, need, stream_sse, text_of  # noqa: E402
from _common import run  # noqa: E402

ROUNDS = 5
TTFT_P50_MS = 8000
TTFT_P95_MS = 30000
TTFT_HARD_MS = 60000
TPOT_P50_MS = 30
TPOT_P95_MS = 45
PROMPT = "用中文写一段 80 字左右的说明：什么是首字时延。"

_state: dict[str, list] = {"ttft": [], "tpot": []}


def _pct(xs: list[float], q: float) -> float:
    xs = sorted(xs)
    if not xs:
        return float("nan")
    k = max(0, min(len(xs) - 1, int(round((len(xs) - 1) * q))))
    return xs[k]


def _sample(ctx):
    ev, meta = stream_sse(ctx, "/chat/completions",
                          {"model": ctx.model, "max_tokens": 160,
                           "messages": [msg("user", PROMPT)]})
    need(meta.get("status") == 200, f"流式 HTTP {meta.get('status')} {str(meta.get('error'))[:160]}")
    need(bool(ev), "流式没有任何事件")
    need(bool("".join(text_of(e) for e in ev).strip()), "流式只有事件没有正文")
    ttft = meta.get("first_chunk_ms")
    need(isinstance(ttft, (int, float)), "拿不到首字时间戳")
    times = meta.get("chunk_times") or []
    _state["ttft"].append(float(ttft))
    if len(times) >= 2:
        span = float(times[-1]) - float(times[0])
        _state["tpot"].append(span / max(1, len(times) - 1))


def _ensure(ctx):
    if not _state["ttft"]:
        for _ in range(ROUNDS):
            _sample(ctx)
    need(len(_state["ttft"]) >= 3, f"有效样本不足：{_state['ttft']}")


def g1_01(ctx):
    _ensure(ctx)
    p50 = _pct(_state["ttft"], 0.5)
    need(p50 <= TTFT_P50_MS, f"TTFT P50={p50:.0f}ms 超过基线 {TTFT_P50_MS}ms（样本 {_state['ttft']}）")
    return f"TTFT P50={p50:.0f}ms"


def g1_02(ctx):
    _ensure(ctx)
    xs = _state["ttft"]
    p95 = max(xs) if len(xs) < 5 else _pct(xs, 0.95)
    need(max(xs) < TTFT_HARD_MS, f"单次 TTFT {max(xs):.0f}ms ≥ {TTFT_HARD_MS}ms：用户会以为卡死")
    need(p95 < TTFT_P95_MS, f"TTFT 尾延迟 {p95:.0f}ms ≥ {TTFT_P95_MS}ms（样本 {xs}）")
    return f"TTFT 最大 {max(xs):.0f}ms"


def g1_03(ctx):
    _ensure(ctx)
    need(len(_state["tpot"]) >= 3, f"可算 TPOT 的样本不足：{_state['tpot']}")
    p50 = _pct(_state["tpot"], 0.5)
    p95 = max(_state["tpot"]) if len(_state["tpot"]) < 5 else _pct(_state["tpot"], 0.95)
    need(p50 < TPOT_P50_MS, f"TPOT P50={p50:.1f}ms ≥ {TPOT_P50_MS}ms：吐字太慢（样本 {_state['tpot']}）")
    need(p95 <= TPOT_P95_MS, f"TPOT P95={p95:.1f}ms > {TPOT_P95_MS}ms（样本 {_state['tpot']}）")
    return f"TPOT P50={p50:.1f}ms P95={p95:.1f}ms"


CASES = [
    ("G1-01", "TTFT P50 ≤ 8s", g1_01),
    ("G1-02", "TTFT 尾延迟 < 30s", g1_02),
    ("G1-03", "TPOT P50<30ms / P95≤45ms", g1_03),
]

if __name__ == "__main__":
    sys.exit(run("G1 时延基线", CASES))
