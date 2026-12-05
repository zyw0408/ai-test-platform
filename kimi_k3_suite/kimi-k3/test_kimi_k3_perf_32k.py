#!/usr/bin/env python3
"""kimi-k3 · 32k 标准场景压测。

对齐自测指导 §3.1（MTB 等价工具）：
  - 分布：init / num-rounds / turn-interval / input-length / output-length
  - 到达率 0.08→1 会话/秒，爬坡 600s；ShareGPT 类多轮对话（自然续聊，不强迫写满 max_tokens）
  - 完整模式：无固定并发；到达率 0.08→1 / 600s 使观测 TPM 爬升；近 60s Peak TPM 达目标则停（对齐客户第一次）
  - max_tokens 仅作单次上限；性能请求不带 reasoning_effort

运行模式:
  --dry-run   不发真实 HTTP，用本地桩数据走完整流程（零费用）
  --smoke     轻量冒烟（少量会话/短爬坡）；会打真实 API（无需 --yes）
  --yes       确认产生费用；仅完整模式需要（非 dry-run 且非 smoke 时缺少则退出）
  完整模式    不加 --smoke：按上方参考配置压测（费用较高，需 --yes）

用法:
  python3 test_kimi_k3_perf_32k.py --dry-run
  SUPPLIER_NAME='your-name' API_KEY='sk-XXXX' BASE_URL='https://your-gateway.example/v1' \\
    python3 test_kimi_k3_perf_32k.py --smoke
  SUPPLIER_NAME='your-name' API_KEY='sk-XXXX' BASE_URL='https://your-gateway.example/v1' \\
    python3 test_kimi_k3_perf_32k.py --yes
"""

from __future__ import annotations

import argparse
import concurrent.futures
import html
import json
import math
import os
import random
import statistics
import sys
import threading
import time
import uuid
from collections import deque
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

FAMILY_DIR = Path(__file__).resolve().parent
SCRIPTS_DIR = FAMILY_DIR.parent
RESULTS_DIR = SCRIPTS_DIR / "results"
ASSETS_DIR = SCRIPTS_DIR / "common" / "assets"
ECHARTS_JS = ASSETS_DIR / "echarts.min.js"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))
from common.report_footer import html_report_footer, purpose_for  # noqa: E402

DEFAULT_BASE_URL = "https://your-gateway.example"
DEFAULT_MODEL = "kimi-k3"
DEFAULT_SUPPLIER_NAME = "unknown"

# ---------------------------------------------------------------------------
# 性能压测参考分布（Benchmark 参数）
# ---------------------------------------------------------------------------
DIST_NUM_ROUNDS = {
    "avg": 30.2,
    "p50": 25.0,
    "p75": 34.0,
    "p90": 47.0,
    "p95": 57.0,
}
DIST_TURN_INTERVAL = {
    "avg": 18.6,
    "p50": 4.0,
    "p75": 10.0,
    "p90": 35.0,
    "p95": 86.0,
}
DIST_INIT_PROMPT = {
    "avg": 28568.9,
    "p50": 21983.0,
    "p95": 74262.9,
}
DIST_INPUT_FOLLOWUP = {
    "avg": 1352.6,
    "p50": 493.0,
    "p95": 4740.0,
}
DIST_OUTPUT = {
    "avg": 345.8,
    "p50": 68.0,
    "p95": 1514.0,
}

# 文档标题「平均 32k 输入 / 300 输出」——与上表 avg 同数量级
TARGET_INPUT_TOKENS = 32_000
INPUT_MIN = 4_000
INPUT_MAX = 80_000  # 覆盖 init-prompt p95≈74k
MAX_OUTPUT_TOKENS = 346  # ≈ output-length avg；单次请求上限兜底
TURNS_PER_SESSION = 30  # ≈ num-rounds avg；全量默认按分布采样
SMOKE_TURNS = 3
STREAM_PCT = 90

# 会话池：指导 arrival 0.08→1 / 600s 在爬坡期内约投放 324 个会话。
# 客户第一次 Round0=203 ≈ 471s 到达积分（~208），第二次仅用到约 50 个会话就停了；
# 两次真实数据都远没跑到 360，所以按到达积分留够余量即可，不按理论稳态峰值（更大、
# 但从未在真实数据里出现过）硬撑池子——那样会让默认场景多开几倍线程，得不偿失。
# 如果某次真跑到会话池耗尽（stop_reason=all_sessions_completed 且未达 target_tpm），
# aggregate() 会在 notes 里明确提示，而不是默默把池子撑到理论上限。
DEFAULT_SESSIONS = 360
SMOKE_SESSIONS = 4
# 0 = 不限制在途会话（MTB 无固定并发；并发由到达率 + 多轮自然形成）
DEFAULT_CONCURRENCY = 0
SMOKE_CONCURRENCY = 1
# 兜底请求上限（主停因为 target_tpm / ttft_sla）：真实数据里 target_tpm_reached 最多
# 用到约 983 请求，ttft_sla_exceeded 只需约 81 请求；1200 留约 1.2x 余量，
# 既能覆盖稍慢但合格的通道，又避免通道卡住时无限烧 token。
DEFAULT_MAX_REQUESTS = 1200
SMOKE_MAX_REQUESTS = 12
# target_tpm / ttft_sla 是两条独立的停测判据：60s 滑窗 Peak TPM（近 60s 输入 token，
# 不是全程平均）达到 target_tpm 时触发 target_tpm_reached；累计 TTFT P50 超过
# ttft_sla_ms 时触发 ttft_sla_exceeded。
DEFAULT_TPM_START = 300_000
DEFAULT_TPM_END = 12_000_000
DEFAULT_TARGET_TPM = 10_000_000
DEFAULT_TTFT_SLA_MS = 8_000.0
TARGET_TPM_WINDOW_S = 60.0
TARGET_TPM_MIN_ELAPSED_S = 30.0
# 样本过少时 p50 不稳，避免刚过阈值就因样本量不足而误判熔断。
TTFT_SLA_MIN_SAMPLES = 50
TTFT_SLA_MIN_ELAPSED_S = 60.0
# 默认到达率：0.08→1，ramp 600s
DEFAULT_ARRIVAL_RATE_START = 0.08
DEFAULT_ARRIVAL_RATE_END = 1.0
DEFAULT_RAMP_SECONDS = 600.0
SMOKE_ARRIVAL_RATE_START = 0.08
SMOKE_ARRIVAL_RATE_END = 0.2
SMOKE_RAMP_SECONDS = 15.0
# turn-interval avg=18.6
DEFAULT_TURN_INTERVAL = 18.6
SMOKE_TURN_INTERVAL = 0.0
SMOKE_TPM_START = 20_000
SMOKE_TPM_END = 40_000


def compute_peak_input_tpm(
    events: list[tuple[float, int]], *, window_s: float = 60.0
) -> float:
    """任意 60s 窗口内的最大输入 TPM（窗口 token 数；60s 窗下即 tok/min）。

    与停测、报告同一口径：以请求完成时刻为右端点的滑窗，不把令牌桶内部计数算进来。
    """
    if not events:
        return 0.0
    events = sorted(events, key=lambda x: x[0])
    peak = 0.0
    tokens = 0
    j = 0
    for i, (t, tok) in enumerate(events):
        tokens += tok
        cutoff = t - window_s
        while j <= i and events[j][0] < cutoff:
            tokens -= events[j][1]
            j += 1
        if tokens > peak:
            peak = float(tokens)
    return peak


def inflight_workers(concurrency: int, sessions_n: int) -> int:
    if concurrency <= 0:
        return max(int(sessions_n), 1)
    return max(int(concurrency), 1)


def inflight_label(concurrency: int, sessions_n: int) -> str:
    if concurrency <= 0:
        return f"unlimited (≤{sessions_n})"
    return str(concurrency)

# 参考基线阈值
BASELINE_RPS_MIN = 0.6
BASELINE_TTFT_P50_MS_MAX = 8_000
BASELINE_TPOT_P50_MS_MAX = 30
BASELINE_TTFT_P95_MS_MAX = 30_000
BASELINE_TPOT_P95_MS_MAX = 45
BASELINE_CACHE_STEADY_PCT_MIN = 60.0
# 平均输出过短时 TPOT/ITL 不能与「300 output」基线对比（客户报告 avg output≈344）
OUTPUT_MIN_FOR_TPOT = 80.0
TARGET_OUTPUT_TOKENS = DIST_OUTPUT["avg"]

SYSTEM_PROMPT = (
    "You are a helpful assistant in a multi-turn conversation. "
    "Reply naturally in Chinese based on the context."
)

_UNIT = "lorem ipsum dolor sit amet consectetur adipiscing elit "
_TOKEN_BUCKET_LOCK = threading.Lock()


def get_base_url() -> str:
    return os.environ.get("BASE_URL", DEFAULT_BASE_URL).rstrip("/")


def get_api_key() -> str:
    return (os.environ.get("API_KEY") or "").strip()


def get_model() -> str:
    return os.environ.get("MODEL", DEFAULT_MODEL)


def get_supplier_name() -> str:
    return os.environ.get("SUPPLIER_NAME", DEFAULT_SUPPLIER_NAME)


def apply_runtime_env(
    *,
    api_key: str | None = None,
    base_url: str | None = None,
    supplier_name: str | None = None,
    model: str | None = None,
) -> None:
    """命令行参数写入环境（优先于未设置的环境变量）。"""
    if api_key:
        os.environ["API_KEY"] = api_key.strip()
    if base_url:
        os.environ["BASE_URL"] = base_url.strip().rstrip("/")
    if supplier_name:
        os.environ["SUPPLIER_NAME"] = supplier_name.strip()
    if model:
        os.environ["MODEL"] = model.strip()


def supplier_dirname() -> str:
    """文件系统安全的目录名（写入结果目录用）。"""
    name = (get_supplier_name() or DEFAULT_SUPPLIER_NAME).strip() or DEFAULT_SUPPLIER_NAME
    for ch in ("/", "\\", ":", ".."):
        name = name.replace(ch, "_")
    return name


def chat_url() -> str:
    base = get_base_url().rstrip("/")
    if base.endswith("/chat/completions"):
        return base
    if base.endswith("/v1"):
        return f"{base}/chat/completions"
    return f"{base}/v1/chat/completions"


def _as_int(value: Any) -> int | None:
    if value is None:
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def extract_usage(body: dict[str, Any] | None) -> dict[str, int]:
    if not isinstance(body, dict):
        return {"prompt_tokens": 0, "completion_tokens": 0, "cached_tokens": 0}
    usage = body.get("usage") or {}
    if not isinstance(usage, dict):
        usage = {}
    details = usage.get("prompt_tokens_details") or {}
    if not isinstance(details, dict):
        details = {}
    cached = 0
    for val in (
        usage.get("cached_tokens"),
        usage.get("cache_read_input_tokens"),
        usage.get("prompt_cache_hit_tokens"),
        details.get("cached_tokens"),
        details.get("cache_read_tokens"),
        details.get("cache_read_input_tokens"),
    ):
        n = _as_int(val)
        if n:
            cached = n
            break
    return {
        "prompt_tokens": _as_int(usage.get("prompt_tokens")) or 0,
        "completion_tokens": _as_int(usage.get("completion_tokens")) or 0,
        "cached_tokens": cached,
    }


def merge_usage(base: dict[str, int], incoming: dict[str, int]) -> dict[str, int]:
    """流式多包 usage：保留更大的 cached_tokens，避免末包缺字段把命中率打成 0。"""
    out = {
        "prompt_tokens": int(base.get("prompt_tokens") or 0),
        "completion_tokens": int(base.get("completion_tokens") or 0),
        "cached_tokens": int(base.get("cached_tokens") or 0),
    }
    for key in ("prompt_tokens", "completion_tokens"):
        val = int(incoming.get(key) or 0)
        if val:
            out[key] = val
    inc_cached = int(incoming.get("cached_tokens") or 0)
    if inc_cached > out["cached_tokens"]:
        out["cached_tokens"] = inc_cached
    return out


def percentile(values: list[float], p: float) -> float | None:
    if not values:
        return None
    xs = sorted(values)
    if len(xs) == 1:
        return float(xs[0])
    k = (len(xs) - 1) * (p / 100.0)
    f = int(k)
    c = min(f + 1, len(xs) - 1)
    if f == c:
        return float(xs[f])
    return float(xs[f] + (xs[c] - xs[f]) * (k - f))


def pct_block(values: list[float]) -> dict[str, float | int | None]:
    """分位汇总：avg / p50 / p75 / p90 / p95 / p99。"""
    nums = [float(x) for x in values if x is not None]
    return {
        "avg": round(statistics.mean(nums), 4) if nums else None,
        "p50": percentile(nums, 50),
        "p75": percentile(nums, 75),
        "p90": percentile(nums, 90),
        "p95": percentile(nums, 95),
        "p99": percentile(nums, 99),
        "samples": len(nums),
    }


def build_pad(target_tokens: int, chars_per_token: float = 4.0) -> str:
    need = max(1, int(target_tokens * chars_per_token))
    repeats = max(1, need // len(_UNIT) + 1)
    return (_UNIT * repeats)[:need]


def sample_from_dist(
    spec: dict[str, float],
    rng: random.Random,
    *,
    lo: float,
    hi: float,
) -> float:
    """按分位分布做分段线性 CDF 采样。"""
    points: list[tuple[float, float]] = []
    for key, p in (("p50", 0.50), ("p75", 0.75), ("p90", 0.90), ("p95", 0.95)):
        if key in spec:
            points.append((p, float(spec[key])))
    if not points:
        center = float(spec.get("avg", (lo + hi) / 2.0))
        return max(lo, min(hi, center))
    points.sort(key=lambda x: x[0])
    if points[0][0] > 0.05:
        points = [(0.05, max(lo, points[0][1] * 0.55))] + points
    if points[-1][0] < 0.99:
        points = points + [(0.99, min(hi, points[-1][1] * 1.15))]
    u = rng.random()
    for i in range(len(points) - 1):
        p0, v0 = points[i]
        p1, v1 = points[i + 1]
        if p0 <= u <= p1:
            t = 0.0 if p1 <= p0 else (u - p0) / (p1 - p0)
            return max(lo, min(hi, v0 + t * (v1 - v0)))
    return max(lo, min(hi, points[-1][1]))


def sample_rounds(rng: random.Random, *, fixed: int | None = None) -> int:
    if fixed is not None:
        return max(1, int(fixed))
    return max(
        1,
        int(
            round(
                sample_from_dist(
                    DIST_NUM_ROUNDS, rng, lo=1.0, hi=float(DIST_NUM_ROUNDS["p95"])
                )
            )
        ),
    )


def sample_turn_interval_s(rng: random.Random, *, fixed: float | None = None) -> float:
    if fixed is not None:
        return max(0.0, float(fixed))
    return float(
        sample_from_dist(DIST_TURN_INTERVAL, rng, lo=0.0, hi=float(DIST_TURN_INTERVAL["p95"]))
    )


def sample_init_tokens(rng: random.Random, *, fixed: int | None = None) -> int:
    if fixed is not None:
        return max(INPUT_MIN, min(INPUT_MAX, int(fixed)))
    return int(
        round(sample_from_dist(DIST_INIT_PROMPT, rng, lo=float(INPUT_MIN), hi=float(INPUT_MAX)))
    )


def sample_followup_tokens(rng: random.Random) -> int:
    return int(
        round(
            sample_from_dist(
                DIST_INPUT_FOLLOWUP, rng, lo=64.0, hi=float(DIST_INPUT_FOLLOWUP["p95"])
            )
        )
    )


def sample_output_tokens(rng: random.Random) -> int:
    return max(
        16,
        int(
            round(
                sample_from_dist(DIST_OUTPUT, rng, lo=16.0, hi=float(DIST_OUTPUT["p95"]))
            )
        ),
    )


def pad_slice(master_pad: str, tokens: int, chars_per_token: float = 4.0) -> str:
    need = max(1, int(tokens * chars_per_token))
    if need <= len(master_pad):
        return master_pad[:need]
    repeats = need // len(master_pad) + 1
    return (master_pad * repeats)[:need]


class TpmLimiter:
    """简易 TPM 令牌桶（按预估 tokens 匀速消耗）。"""

    def __init__(self, tpm_start: float, tpm_end: float, duration_hint_s: float) -> None:
        self.tpm_start = max(tpm_start, 1.0)
        self.tpm_end = max(tpm_end, self.tpm_start)
        self.duration_hint_s = max(duration_hint_s, 1.0)
        self.t0 = time.perf_counter()
        self.tokens_spent = 0.0
        self.peak_tpm = 0.0

    def current_tpm(self) -> float:
        elapsed = time.perf_counter() - self.t0
        ratio = min(1.0, elapsed / self.duration_hint_s)
        return self.tpm_start + (self.tpm_end - self.tpm_start) * ratio

    def acquire(self, tokens: float) -> None:
        tokens = max(tokens, 1.0)
        while True:
            with _TOKEN_BUCKET_LOCK:
                elapsed = max(time.perf_counter() - self.t0, 1e-6)
                allowed = self.current_tpm() * (elapsed / 60.0)
                if self.tokens_spent + tokens <= allowed + 1:
                    self.tokens_spent += tokens
                    inst_tpm = self.tokens_spent / (elapsed / 60.0)
                    if inst_tpm > self.peak_tpm:
                        self.peak_tpm = inst_tpm
                    return
                deficit = self.tokens_spent + tokens - allowed
                tpm = self.current_tpm()
                sleep_s = min(2.0, max(0.01, deficit / tpm * 60.0))
            time.sleep(sleep_s)


class RunController:
    """提前停：对齐 MTB 的 target_tpm_reached（60s Peak TPM）/ ttft_sla_exceeded / 请求数上限。"""

    def __init__(
        self,
        *,
        target_tpm: float | None = None,
        ttft_sla_ms: float | None = None,
        max_requests: int | None = None,
        tpm_window_s: float = TARGET_TPM_WINDOW_S,
        tpm_min_elapsed_s: float = TARGET_TPM_MIN_ELAPSED_S,
        ttft_min_samples: int = TTFT_SLA_MIN_SAMPLES,
        ttft_min_elapsed_s: float = TTFT_SLA_MIN_ELAPSED_S,
    ) -> None:
        self.target_tpm = float(target_tpm) if target_tpm and target_tpm > 0 else None
        self.ttft_sla_ms = float(ttft_sla_ms) if ttft_sla_ms and ttft_sla_ms > 0 else None
        self.max_requests = int(max_requests) if max_requests and max_requests > 0 else None
        self.tpm_window_s = max(float(tpm_window_s), 1.0)
        self.tpm_min_elapsed_s = max(float(tpm_min_elapsed_s), 1.0)
        self.ttft_min_samples = max(int(ttft_min_samples), 1)
        self.ttft_min_elapsed_s = max(float(ttft_min_elapsed_s), 1.0)
        self.stop_reason = "all_sessions_completed"
        self._abort = threading.Event()
        self._lock = threading.Lock()
        self._prompt_tokens = 0
        self._request_count = 0
        self._ttfts: list[float] = []
        # 增量滑窗（deque），语义与 compute_peak_input_tpm 相同：
        # 以最新事件为右端点、回看 tpm_window_s 的 trailing window，O(1) 均摊。
        self._window: deque[tuple[float, int]] = deque()
        self._window_tokens = 0
        self._peak_tpm = 0.0
        self.t0 = time.perf_counter()

    def aborted(self) -> bool:
        return self._abort.is_set()

    def record(
        self,
        *,
        prompt_tokens: int = 0,
        ttft_ms: float | None = None,
        request_completed: bool = False,
    ) -> None:
        with self._lock:
            if request_completed:
                self._request_count += 1
                if (
                    not self._abort.is_set()
                    and self.max_requests is not None
                    and self._request_count >= self.max_requests
                ):
                    self.stop_reason = "max_requests_reached"
                    self._abort.set()
            ptok = max(0, int(prompt_tokens or 0))
            elapsed = max(time.perf_counter() - self.t0, 1e-6)
            if ptok:
                self._prompt_tokens += ptok
                self._window.append((elapsed, ptok))
                self._window_tokens += ptok
                cutoff = elapsed - self.tpm_window_s
                while self._window and self._window[0][0] < cutoff:
                    _, tok = self._window.popleft()
                    self._window_tokens -= tok
                window_tpm = self._window_tokens / (self.tpm_window_s / 60.0)
                if window_tpm > self._peak_tpm:
                    self._peak_tpm = window_tpm
            if ttft_ms is not None:
                self._ttfts.append(float(ttft_ms))
            if self._abort.is_set():
                return
            if (
                self.target_tpm is not None
                and elapsed >= self.tpm_min_elapsed_s
                and self._peak_tpm >= self.target_tpm
            ):
                self.stop_reason = "target_tpm_reached"
                self._abort.set()
                return
            if (
                self.ttft_sla_ms is not None
                and elapsed >= self.ttft_min_elapsed_s
                and len(self._ttfts) >= self.ttft_min_samples
            ):
                p50 = percentile(self._ttfts, 50)
                if p50 is not None and float(p50) > self.ttft_sla_ms:
                    self.stop_reason = "ttft_sla_exceeded"
                    self._abort.set()


def session_arrival_times(
    n: int, rate_start: float, rate_end: float, ramp_s: float
) -> list[float]:
    """开环到达：线性爬坡后再按终点速率投放，返回每会话相对 t0 的启动时刻。"""
    n = max(int(n), 0)
    r0 = max(float(rate_start), 1e-6)
    r1 = max(float(rate_end), r0)
    ramp_s = max(float(ramp_s), 1e-6)
    n_ramp = (r0 + r1) / 2.0 * ramp_s
    times: list[float] = []
    for i in range(n):
        target = float(i)
        if target <= n_ramp:
            a = (r1 - r0) / (2.0 * ramp_s)
            b = r0
            if abs(a) < 1e-12:
                t = target / b
            else:
                disc = b * b + 4.0 * a * target
                t = (-b + math.sqrt(max(disc, 0.0))) / (2.0 * a)
            times.append(max(0.0, t))
        else:
            times.append(ramp_s + (target - n_ramp) / r1)
    return times


def post_chat_once(
    body: dict[str, Any],
    *,
    stream: bool,
    timeout: float = 600.0,
) -> dict[str, Any]:
    url = chat_url()
    headers = {
        "Content-Type": "application/json",
        "Authorization": f"Bearer {get_api_key()}",
    }
    payload = dict(body)
    payload["stream"] = stream
    if stream:
        payload["stream_options"] = {"include_usage": True}
    raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = Request(url, data=raw, headers=headers, method="POST")
    t0 = time.perf_counter()
    ttft_ms: float | None = None
    itls_ms: list[float] = []
    last_token_t: float | None = None
    completion_chunks = 0
    usage: dict[str, int] = {"prompt_tokens": 0, "completion_tokens": 0, "cached_tokens": 0}
    text_parts: list[str] = []
    status: int | None = None
    error: str | None = None

    try:
        with urlopen(req, timeout=timeout) as resp:
            status = resp.status
            if not stream:
                body_text = resp.read().decode("utf-8", errors="replace")
                e2e_ms = (time.perf_counter() - t0) * 1000
                try:
                    data = json.loads(body_text)
                except json.JSONDecodeError:
                    return {
                        "ok": False,
                        "status": status,
                        "error": "invalid json",
                        "e2e_ms": e2e_ms,
                        "ttft_ms": None,
                        "tpot_ms": None,
                        "itls_ms": [],
                        "usage": usage,
                        "stream": False,
                    }
                usage = extract_usage(data if isinstance(data, dict) else None)
                msg = (((data or {}).get("choices") or [{}])[0].get("message") or {})
                content = msg.get("content") or ""
                # 非流式：无真实 TTFT，用 e2e 近似不计入 TTFT 分位
                return {
                    "ok": 200 <= status < 300,
                    "status": status,
                    "error": None if 200 <= status < 300 else f"HTTP {status}",
                    "e2e_ms": e2e_ms,
                    "ttft_ms": None,
                    "tpot_ms": (
                        e2e_ms / usage["completion_tokens"]
                        if usage["completion_tokens"] > 0
                        else None
                    ),
                    "itls_ms": [],
                    "usage": usage,
                    "stream": False,
                    "content": content if isinstance(content, str) else "",
                    "content_len": len(content) if isinstance(content, str) else 0,
                }

            # streaming
            while True:
                line = resp.readline()
                if not line:
                    break
                line_s = line.decode("utf-8", errors="replace").strip()
                if not line_s or not line_s.startswith("data:"):
                    continue
                data_s = line_s[5:].strip()
                if data_s == "[DONE]":
                    break
                try:
                    obj = json.loads(data_s)
                except json.JSONDecodeError:
                    continue
                if obj.get("usage"):
                    usage = merge_usage(usage, extract_usage(obj))
                choices = obj.get("choices") or []
                if not choices:
                    continue
                delta = choices[0].get("delta") or {}
                piece = delta.get("content") or delta.get("reasoning_content") or ""
                visible = delta.get("content") or ""
                if piece:
                    now = time.perf_counter()
                    if ttft_ms is None:
                        ttft_ms = (now - t0) * 1000
                    if last_token_t is not None:
                        itls_ms.append((now - last_token_t) * 1000)
                    last_token_t = now
                    completion_chunks += 1
                    if visible:
                        text_parts.append(visible)
    except HTTPError as e:
        status = e.code
        error = f"HTTP {e.code}"
        try:
            err_body = e.read().decode("utf-8", errors="replace")[:300]
            error += f" · {err_body}"
        except Exception:  # noqa: BLE001
            pass
    except (URLError, TimeoutError, OSError) as e:
        error = f"{type(e).__name__}: {e}"

    e2e_ms = (time.perf_counter() - t0) * 1000
    ctok = usage["completion_tokens"] or completion_chunks
    tpot = None
    if ttft_ms is not None and ctok > 0 and e2e_ms > ttft_ms:
        tpot = (e2e_ms - ttft_ms) / ctok
    content = "".join(text_parts)
    return {
        "ok": error is None and status is not None and 200 <= status < 300,
        "status": status,
        "error": error,
        "e2e_ms": e2e_ms,
        "ttft_ms": ttft_ms,
        "tpot_ms": tpot,
        "itls_ms": itls_ms,
        "usage": usage,
        "stream": stream,
        "content": content,
        "content_len": len(content),
    }


def run_session(
    session_idx: int,
    *,
    model: str,
    master_pad: str,
    stream: bool,
    dry_run: bool,
    limiter: TpmLimiter | None,
    turns: int,
    turn_interval: float | None,
    sample_dists: bool,
    init_tokens: int,
    chars_per_token: float = 4.0,
    rng: random.Random | None = None,
    run_t0: float | None = None,
    scheduled_s: float = 0.0,
    controller: RunController | None = None,
) -> dict[str, Any]:
    """一次多轮会话：长 init + 后续短输入 + 轮间间隔（ShareGPT 类自然续聊）。"""
    rng = rng or random.Random(session_idx * 9973 + 17)
    origin = run_t0 if run_t0 is not None else time.perf_counter()
    turns_out: list[dict[str, Any]] = []
    messages: list[dict[str, Any]] = [
        {"role": "system", "content": SYSTEM_PROMPT},
    ]
    init_pad = pad_slice(master_pad, init_tokens, chars_per_token)
    abort_err: str | None = None
    context_est = 0

    for turn in range(1, turns + 1):
        if controller is not None and controller.aborted():
            abort_err = f"aborted: {controller.stop_reason}"
            break
        if turn > 1:
            wait_s = (
                sample_turn_interval_s(rng, fixed=None)
                if sample_dists and turn_interval is None
                else max(0.0, float(turn_interval or 0.0))
            )
            if wait_s > 0 and not dry_run:
                time.sleep(wait_s)
            if controller is not None and controller.aborted():
                abort_err = f"aborted: {controller.stop_reason}"
                break

        out_budget = (
            sample_output_tokens(rng) if sample_dists else MAX_OUTPUT_TOKENS
        )
        if turn == 1:
            follow_tokens = init_tokens
            user_content = (
                f"[session={session_idx} turn=1] 以下是长上下文材料，请阅读并用中文自然回应，"
                f"便于继续多轮讨论（init≈{init_tokens} tokens）。\n\n{init_pad}"
            )
        else:
            follow_tokens = (
                sample_followup_tokens(rng) if sample_dists else int(DIST_INPUT_FOLLOWUP["avg"])
            )
            follow_pad = pad_slice(master_pad, follow_tokens, chars_per_token)
            user_content = (
                f"[session={session_idx} turn={turn}] 请结合上文继续这一话题：\n\n{follow_pad}"
            )

        est_tokens = context_est + follow_tokens + out_budget
        context_est += follow_tokens
        if limiter is not None:
            limiter.acquire(est_tokens)

        messages.append({"role": "user", "content": user_content})
        body = {
            "model": model,
            "messages": messages,
            "max_tokens": out_budget,
            "user": f"kimik3-perf-{session_idx}",
        }

        t_start_s = time.perf_counter() - origin
        if dry_run:
            prompt = follow_tokens if turn == 1 else follow_tokens + init_tokens // 4
            cached = int(prompt * 0.85) if turn > 1 else 0
            out_tok = max(16, min(out_budget, int(round(sample_from_dist(DIST_OUTPUT, rng, lo=16.0, hi=float(DIST_OUTPUT["p95"]))))))
            ttft = 280.0 if stream else None
            e2e = (ttft or 1200.0) + 26.0 * out_tok
            sample = {
                "ok": True,
                "status": 0,
                "error": None,
                "e2e_ms": e2e,
                "ttft_ms": ttft,
                "tpot_ms": 26.0 if stream else (e2e / out_tok if out_tok else None),
                "itls_ms": [26.0, 26.0, 26.0] if stream else [],
                "usage": {
                    "prompt_tokens": prompt,
                    "completion_tokens": out_tok,
                    "cached_tokens": cached,
                },
                "stream": stream,
                "content": f"dry-run 回应 turn {turn}",
                "content_len": 32,
                "max_tokens": out_budget,
                "follow_tokens_est": follow_tokens,
            }
        else:
            sample = post_chat_once(body, stream=stream, timeout=600)
            sample["max_tokens"] = out_budget
            sample["follow_tokens_est"] = follow_tokens

        sample["turn"] = turn
        sample["t_start_s"] = t_start_s
        sample["t_end_s"] = time.perf_counter() - origin
        assistant_text = str(sample.pop("content", None) or "").strip()
        if controller is not None:
            controller.record(
                prompt_tokens=int((sample.get("usage") or {}).get("prompt_tokens") or 0),
                ttft_ms=sample.get("ttft_ms") if isinstance(sample.get("ttft_ms"), (int, float)) else None,
                request_completed=True,
            )
        actual_out = int((sample.get("usage") or {}).get("completion_tokens") or 0)
        context_est += actual_out if actual_out > 0 else 0
        turns_out.append(sample)
        if not sample.get("ok"):
            break
        messages.append(
            {
                "role": "assistant",
                "content": assistant_text or f"(empty turn {turn})",
            }
        )

    first = turns_out[0] if turns_out else {}
    # 真实请求错误 vs 达标/熔断提前停：后者不算通道失败
    turn_err = next((t.get("error") for t in turns_out if t.get("error")), None)
    turns_ok = bool(turns_out) and all(t.get("ok") for t in turns_out)
    completed = len(turns_out) == turns
    abort_reason: str | None = None
    if abort_err and abort_err.startswith("aborted:"):
        abort_reason = abort_err.split(":", 1)[1].strip() or abort_err
    elif abort_err:
        abort_reason = abort_err
    if turn_err or (turns_out and not turns_ok):
        result = "FAIL"
        ok = False
    elif abort_reason:
        result = "ABORT"
        ok = True
    elif completed and turns_ok:
        result = "PASS"
        ok = True
    else:
        result = "FAIL"
        ok = False
    return {
        "session_idx": session_idx,
        "stream": stream,
        "ok": ok,
        "result": result,
        "turns_planned": turns,
        "init_tokens": init_tokens,
        "turns": turns_out,
        "scheduled_s": scheduled_s,
        "started_s": first.get("t_start_s"),
        "prompt_tokens_turn1": (first.get("usage") or {}).get("prompt_tokens"),
        "cached_tokens_turn1": (first.get("usage") or {}).get("cached_tokens"),
        "e2e_ms_turn1": first.get("e2e_ms"),
        "ttft_ms_turn1": first.get("ttft_ms"),
        "tpot_ms_turn1": first.get("tpot_ms"),
        "error": turn_err,
        "stop_reason": abort_reason,
    }


def aggregate(
    sessions: list[dict[str, Any]],
    *,
    wall_s: float,
    ramp_s: float = 0.0,
    stop_reason: str = "all_sessions_completed",
    target_tpm: float | None = None,
    sessions_planned: int | None = None,
) -> dict[str, Any]:
    total = len(sessions)
    pass_n = sum(1 for s in sessions if s.get("result") == "PASS")
    aborted = sum(1 for s in sessions if s.get("result") == "ABORT")
    fail = sum(1 for s in sessions if s.get("result") == "FAIL")
    if pass_n + aborted + fail == 0:
        # 兼容旧结果（无 result 字段）
        ok = sum(1 for s in sessions if s.get("ok"))
        fail = total - ok
        aborted = 0
    else:
        ok = pass_n + aborted
    prompt_tokens = [
        int(s["prompt_tokens_turn1"])
        for s in sessions
        if s.get("ok") and isinstance(s.get("prompt_tokens_turn1"), int)
    ]
    e2e = [
        float(s["e2e_ms_turn1"])
        for s in sessions
        if s.get("ok") and s.get("e2e_ms_turn1") is not None
    ]
    ttft = [
        float(s["ttft_ms_turn1"])
        for s in sessions
        if s.get("ok") and s.get("ttft_ms_turn1") is not None
    ]
    tpot = [
        float(s["tpot_ms_turn1"])
        for s in sessions
        if s.get("ok") and s.get("tpot_ms_turn1") is not None
    ]
    itls: list[float] = []
    e2e_all: list[float] = []
    ttft_all: list[float] = []
    tpot_all: list[float] = []
    completion_tokens = 0
    prompt_sum = 0
    cached_sum = 0
    total_requests = 0
    failed_requests = 0
    per_turn: dict[str, dict[str, float | int]] = {}
    prompt_events: list[tuple[float, int]] = []

    for s in sessions:
        for t in s.get("turns") or []:
            turn_no = int(t.get("turn") or 0)
            bucket = per_turn.setdefault(
                str(turn_no),
                {
                    "requests": 0,
                    "failed": 0,
                    "prompt_sum": 0,
                    "cached_sum": 0,
                    "ok": 0,
                    "ttft_sum": 0.0,
                    "ttft_n": 0,
                    "lat_sum": 0.0,
                    "lat_n": 0,
                    "completion_sum": 0,
                },
            )
            # 预期成功的请求若报错：不计入成功，也不计入请求总数 / 吞吐 / 延迟样本
            if not t.get("ok"):
                failed_requests += 1
                bucket["failed"] = int(bucket["failed"]) + 1
                continue
            total_requests += 1
            usage = t.get("usage") or {}
            ptok = int(usage.get("prompt_tokens") or 0)
            ctok = int(usage.get("completion_tokens") or 0)
            cached = int(usage.get("cached_tokens") or 0)
            completion_tokens += ctok
            prompt_sum += ptok
            cached_sum += cached
            t_end = t.get("t_end_s")
            if t_end is not None and ptok > 0:
                prompt_events.append((float(t_end), ptok))
            itls.extend(float(x) for x in (t.get("itls_ms") or []))
            if t.get("e2e_ms") is not None:
                e2e_all.append(float(t["e2e_ms"]))
            if t.get("ttft_ms") is not None:
                ttft_all.append(float(t["ttft_ms"]))
            if t.get("tpot_ms") is not None:
                tpot_all.append(float(t["tpot_ms"]))
            bucket["requests"] = int(bucket["requests"]) + 1
            bucket["prompt_sum"] = int(bucket["prompt_sum"]) + ptok
            bucket["cached_sum"] = int(bucket["cached_sum"]) + cached
            bucket["completion_sum"] = int(bucket["completion_sum"]) + ctok
            bucket["ok"] = int(bucket["ok"]) + 1
            if t.get("ttft_ms") is not None:
                bucket["ttft_sum"] = float(bucket["ttft_sum"]) + float(t["ttft_ms"])
                bucket["ttft_n"] = int(bucket["ttft_n"]) + 1
            if t.get("e2e_ms") is not None:
                bucket["lat_sum"] = float(bucket["lat_sum"]) + float(t["e2e_ms"])
                bucket["lat_n"] = int(bucket["lat_n"]) + 1

    cache_by_turn: dict[str, Any] = {}
    for turn_no, b in sorted(per_turn.items(), key=lambda x: int(x[0])):
        hit = (int(b["cached_sum"]) / int(b["prompt_sum"]) * 100.0) if int(b["prompt_sum"]) else 0.0
        cache_by_turn[turn_no] = {
            "requests": b["requests"],
            "failed": b.get("failed", 0),
            "ok": b["ok"],
            "prompt_tokens": b["prompt_sum"],
            "cached_tokens": b["cached_sum"],
            "cache_hit_rate_pct": round(hit, 4),
            "ttft_avg_ms": (
                round(float(b["ttft_sum"]) / int(b["ttft_n"]), 4) if int(b["ttft_n"]) else None
            ),
            "latency_avg_ms": (
                round(float(b["lat_sum"]) / int(b["lat_n"]), 4) if int(b["lat_n"]) else None
            ),
        }

    # 稳态轮次：turn>=2 的命中率（首轮无历史，命中接近 0 属正常）
    steady_prompt = sum(int(v["prompt_tokens"]) for k, v in cache_by_turn.items() if int(k) >= 2)
    steady_cached = sum(int(v["cached_tokens"]) for k, v in cache_by_turn.items() if int(k) >= 2)
    steady_hit = (steady_cached / steady_prompt * 100.0) if steady_prompt else 0.0

    prompt_p50 = percentile([float(x) for x in prompt_tokens], 50)
    in_range = prompt_p50 is not None and INPUT_MIN <= prompt_p50 <= INPUT_MAX
    near_target = prompt_p50 is not None and abs(
        prompt_p50 - float(DIST_INIT_PROMPT["avg"])
    ) <= 12_000
    success_rate = (ok / total * 100.0) if total else 0.0
    cache_hit_rate = (cached_sum / prompt_sum * 100.0) if prompt_sum else 0.0
    rps = total_requests / wall_s if wall_s > 0 else 0.0
    session_rps = total / wall_s if wall_s > 0 else 0.0
    rpm = rps * 60.0
    out_tok_s = completion_tokens / wall_s if wall_s > 0 else 0.0
    in_tok_s = prompt_sum / wall_s if wall_s > 0 else 0.0

    # 爬坡结束后的稳态吞吐（按请求开始时刻切窗口）
    # 注意：会话很少、高并发时，绝大多数请求会在爬坡期内就启动，
    # 爬坡后窗口样本极少，此时「稳态 rps」会严重低估，不能用于基线判定。
    ramp_cut = max(float(ramp_s or 0.0), 0.0)
    steady_turns = [
        t
        for s in sessions
        for t in (s.get("turns") or [])
        if t.get("ok") and float(t.get("t_start_s") or 0.0) >= ramp_cut
    ]
    steady_dur = max(wall_s - ramp_cut, 0.0)
    if steady_turns and steady_dur >= 1.0:
        win_prompt = sum(int((t.get("usage") or {}).get("prompt_tokens") or 0) for t in steady_turns)
        win_comp = sum(int((t.get("usage") or {}).get("completion_tokens") or 0) for t in steady_turns)
        rps_steady = len(steady_turns) / steady_dur
        in_tok_s_steady = win_prompt / steady_dur
        out_tok_s_steady = win_comp / steady_dur
    else:
        rps_steady = None
        in_tok_s_steady = None
        out_tok_s_steady = None

    ttft_block = pct_block(ttft_all or ttft)
    e2e_block = pct_block(e2e_all or e2e)
    tpot_block = pct_block(tpot_all or tpot)
    itl_block = pct_block(itls)
    avg_output = (completion_tokens / total_requests) if total_requests else 0.0
    output_ok_for_tpot = avg_output >= OUTPUT_MIN_FOR_TPOT

    scenario_ok = bool(in_range and success_rate >= 99.5 and total > 0)
    steady_n = len(steady_turns) if rps_steady is not None else 0
    # 稳态样本需足够：至少 20 条，且不少于总请求的 25%，窗口 ≥ 60s
    steady_usable = bool(
        rps_steady is not None
        and steady_n >= 20
        and steady_n >= max(1, int(total_requests * 0.25))
        and steady_dur >= 60.0
    )
    if steady_usable:
        rps_for_baseline = float(rps_steady)  # type: ignore[arg-type]
        rps_baseline_source = "steady"
    else:
        rps_for_baseline = float(rps)
        rps_baseline_source = "full"
    baseline = {
        "rps_ok": rps_for_baseline >= BASELINE_RPS_MIN,
        "rps_value": round(rps_for_baseline, 4),
        "rps_source": rps_baseline_source,
        "ttft_p50_ok": (
            ttft_block["p50"] is None
            or float(ttft_block["p50"]) <= BASELINE_TTFT_P50_MS_MAX
        ),
        "ttft_p95_ok": (
            ttft_block["p95"] is None
            or float(ttft_block["p95"]) < BASELINE_TTFT_P95_MS_MAX
        ),
        "tpot_p50_ok": (
            tpot_block["p50"] is None
            or float(tpot_block["p50"]) < BASELINE_TPOT_P50_MS_MAX
        ),
        "tpot_p95_ok": (
            tpot_block["p95"] is None
            or float(tpot_block["p95"]) <= BASELINE_TPOT_P95_MS_MAX
        ),
        "cache_steady_ok": steady_hit >= BASELINE_CACHE_STEADY_PCT_MIN,
        "thresholds": {
            "rps_min": BASELINE_RPS_MIN,
            "ttft_p50_ms_max": BASELINE_TTFT_P50_MS_MAX,
            "ttft_p95_ms_max": BASELINE_TTFT_P95_MS_MAX,
            "tpot_p50_ms_max": BASELINE_TPOT_P50_MS_MAX,
            "tpot_p95_ms_max": BASELINE_TPOT_P95_MS_MAX,
            "cache_steady_pct_min": BASELINE_CACHE_STEADY_PCT_MIN,
        },
    }
    # 无 TTFT 样本时不因缺失判失败（例如全非流式）
    # TPOT 仅在平均输出足够（对齐 ~300 output）时计入
    scored = ["rps_ok", "cache_steady_ok"]
    if ttft_block["p50"] is not None:
        scored.append("ttft_p50_ok")
    if ttft_block["p95"] is not None:
        scored.append("ttft_p95_ok")
    tpot_scored = bool(tpot_block["p50"] is not None and output_ok_for_tpot)
    if tpot_scored:
        scored.append("tpot_p50_ok")
        if tpot_block["p95"] is not None:
            scored.append("tpot_p95_ok")
    baseline["tpot_scored"] = tpot_scored
    baseline["passed"] = all(baseline[k] for k in scored)

    peak_tpm_val = compute_peak_input_tpm(prompt_events)

    notes = []
    if not in_range:
        notes.append(
            f"输入 tokens P50={prompt_p50} 不在 [{INPUT_MIN},{INPUT_MAX}] "
            f"（目标≈{TARGET_INPUT_TOKENS}）"
        )
    if avg_output < OUTPUT_MIN_FOR_TPOT:
        notes.append(
            f"平均输出 {round(avg_output, 1)} tok，低于 {int(OUTPUT_MIN_FOR_TPOT)}，"
            f"TPOT/ITL 不能与指导「约 300 输出」对比"
        )
    elif abs(avg_output - TARGET_OUTPUT_TOKENS) > 150:
        notes.append(
            f"平均输出 {round(avg_output, 1)} tok，与目标 {TARGET_OUTPUT_TOKENS} 偏差较大"
        )
    round1 = cache_by_turn.get("2")
    if (
        isinstance(round1, dict)
        and int(round1.get("requests") or 0) >= 3
        and float(round1.get("cache_hit_rate_pct") or 0) < 50.0
    ):
        notes.append(
            f"第 2 轮缓存命中率 {round1.get('cache_hit_rate_pct')}% 偏低（排查 Prefix Cache）"
        )
    if success_rate < 99.5:
        note = f"失败率偏高：success={success_rate:.2f}% fail={fail}/{total}"
        if aborted:
            note += f"（另有 {aborted} 个会话因停测提前结束，已计为 ABORT 非失败）"
        notes.append(note)
    if not baseline["rps_ok"]:
        src = "稳态" if rps_baseline_source == "steady" else "全时段"
        notes.append(
            f"吞吐({src}) {rps_for_baseline:.4f} rps < 基线 {BASELINE_RPS_MIN} rps"
        )
    elif rps_baseline_source == "full" and rps_steady is not None:
        notes.append(
            f"吞吐按全时段 {rps:.4f} rps 判定（爬坡后样本仅 {steady_n}/{total_requests}，"
            f"稳态读数 {rps_steady:.4f} 不具代表性）"
        )
    if ttft_block["p50"] is not None and not baseline["ttft_p50_ok"]:
        notes.append(f"TTFT P50={ttft_block['p50']} 超过基线 {BASELINE_TTFT_P50_MS_MAX} ms")
    if ttft_block["p95"] is not None and not baseline["ttft_p95_ok"]:
        notes.append(
            f"TTFT P95={ttft_block['p95']} 超过基线 {BASELINE_TTFT_P95_MS_MAX} ms"
        )
    if tpot_scored and not baseline["tpot_p50_ok"]:
        notes.append(f"TPOT P50={tpot_block['p50']} 超过基线 {BASELINE_TPOT_P50_MS_MAX} ms")
    if tpot_scored and not baseline["tpot_p95_ok"]:
        notes.append(
            f"TPOT P95={tpot_block['p95']} 超过基线 {BASELINE_TPOT_P95_MS_MAX} ms"
        )
    if not baseline["cache_steady_ok"]:
        notes.append(
            f"稳态缓存命中率 {steady_hit:.2f}% < {BASELINE_CACHE_STEADY_PCT_MIN}%（排查 Prefix Cache）"
        )
    if stop_reason == "max_requests_reached" and target_tpm and peak_tpm_val < target_tpm:
        notes.append(
            f"达到请求数上限（--max-requests）但 Peak TPM={peak_tpm_val:,.0f} "
            f"未达 target_tpm={target_tpm:,.0f}：可能是通道爬坡较慢，"
            f"建议增大 --max-requests 重跑以确认该通道是否真的达不到目标 TPM"
        )
    elif stop_reason and stop_reason != "all_sessions_completed":
        notes.append(f"提前结束：{stop_reason}")
    elif target_tpm and peak_tpm_val < target_tpm:
        planned = sessions_planned if sessions_planned is not None else total
        notes.append(
            f"会话池已用尽（{total}/{planned} 会话全部完成）但 Peak TPM={peak_tpm_val:,.0f} "
            f"未达 target_tpm={target_tpm:,.0f}：可能是会话池不够大，通道爬坡较慢，"
            f"建议增大 --sessions 重跑以确认该通道是否真的达不到目标 TPM"
        )
    if failed_requests:
        notes.append(
            f"失败请求 {failed_requests} 次（不计入总请求数与延迟/吞吐统计）"
        )
    if not notes:
        notes.append("32k 场景参数基本合规")

    return {
        "total_sessions": total,
        "total_requests": total_requests,
        "failed_requests": failed_requests,
        "successful_sessions": ok,
        "failed_sessions": fail,
        "aborted_sessions": aborted,
        "success_rate_pct": round(success_rate, 4),
        "wall_seconds": round(wall_s, 3),
        "duration_seconds": round(wall_s, 3),
        "rps": round(rps, 4),
        "rps_steady": None if rps_steady is None else round(rps_steady, 4),
        "rps_for_baseline": round(rps_for_baseline, 4),
        "rps_baseline_source": rps_baseline_source,
        "steady_usable": steady_usable,
        "steady_window_seconds": round(steady_dur, 3) if rps_steady is not None else None,
        "steady_requests": len(steady_turns) if rps_steady is not None else 0,
        "session_rps": round(session_rps, 4),
        "rpm": round(rpm, 4),
        "completion_tokens_total": completion_tokens,
        "prompt_tokens_total": prompt_sum,
        "cached_tokens_total": cached_sum,
        "output_tokens_per_sec": round(out_tok_s, 4),
        "input_tokens_per_sec": round(in_tok_s, 4),
        "output_tokens_per_sec_steady": (
            None if out_tok_s_steady is None else round(out_tok_s_steady, 4)
        ),
        "input_tokens_per_sec_steady": (
            None if in_tok_s_steady is None else round(in_tok_s_steady, 4)
        ),
        "input_tpm": round(in_tok_s * 60.0, 2),
        "output_tpm": round(out_tok_s * 60.0, 2),
        "peak_tpm": round(peak_tpm_val, 2),
        "avg_prompt_length": round(prompt_sum / total_requests, 2) if total_requests else None,
        "avg_output_length": (
            round(completion_tokens / total_requests, 2) if total_requests else None
        ),
        "tokens_per_sec": round(out_tok_s, 4),  # 兼容旧字段
        "cache_hit_rate_pct": round(cache_hit_rate, 4),
        "cache_hit_rate_steady_pct": round(steady_hit, 4),
        "cache_hit_by_turn": cache_by_turn,
        "prompt_tokens_turn1": {
            "p50": prompt_p50,
            "p95": percentile([float(x) for x in prompt_tokens], 95),
            "mean": statistics.mean(prompt_tokens) if prompt_tokens else None,
            "min": min(prompt_tokens) if prompt_tokens else None,
            "max": max(prompt_tokens) if prompt_tokens else None,
            "in_guidance_range": in_range,
            "near_32k": near_target,
        },
        "ttft_ms": ttft_block,
        "e2e_latency_ms": e2e_block,
        "latency_ms": e2e_block,
        "tpot_ms": tpot_block,
        "itl_ms": itl_block,
        "baseline": baseline,
        "scenario_compliant": scenario_ok,
        "stop_reason": stop_reason or "all_sessions_completed",
        "notes": notes,
    }


_MTB_WIDTH = 60


def _mtb_bar() -> str:
    return "+" + "-" * _MTB_WIDTH + "+"


def _mtb_title(text: str) -> str:
    inner = f" {text.strip()} "
    return "|" + inner.ljust(_MTB_WIDTH) + "|"


def _mtb_kv(label: str, value: str) -> str:
    value = str(value)
    prefix = f" {label}"
    room = _MTB_WIDTH - len(prefix) - len(value)
    dots = "." * max(2, room)
    body = f"{prefix}{dots}{value}"
    return "|" + body[:_MTB_WIDTH].ljust(_MTB_WIDTH) + "|"


def _fmt_s_from_ms(ms: Any) -> str:
    if ms is None:
        return "-"
    v = float(ms)
    if abs(v) < 1.0:
        return f"{v:.1f} ms"
    return f"{v / 1000.0:.2f} s"


def _fmt_ms(ms: Any) -> str:
    if ms is None:
        return "-"
    return f"{float(ms):.2f} ms"


def _fmt_int(n: Any) -> str:
    if n is None:
        return "-"
    try:
        return f"{int(round(float(n))):,}"
    except (TypeError, ValueError):
        return str(n)


def render_mtb_results(report: dict[str, Any]) -> str:
    """生成 MTB BENCHMARK RESULTS 框式文本图示。"""
    m = report["metrics"]
    ttft = m.get("ttft_ms") or {}
    lat = m.get("e2e_latency_ms") or {}
    tpot = m.get("tpot_ms") or {}
    itl = m.get("itl_ms") or {}
    lines = [
        _mtb_bar(),
        _mtb_title("BENCHMARK RESULTS"),
        _mtb_bar(),
        _mtb_kv("Total requests", str(m.get("total_requests") or 0)),
        _mtb_kv("Duration", f"{m.get('duration_seconds') or 0} s"),
        _mtb_kv("Avg prompt length", f"{m.get('avg_prompt_length') or '-'} tok"),
        _mtb_kv("Avg output length", f"{m.get('avg_output_length') or '-'} tok"),
        _mtb_kv("Cache hit rate", f"{m.get('cache_hit_rate_pct')}%"),
        _mtb_kv("Stop reason", str(m.get("stop_reason") or "all_sessions_completed")),
        _mtb_bar(),
        _mtb_title("THROUGHPUT"),
        _mtb_bar(),
        _mtb_kv("Request", f"{m.get('rps')} req/s"),
        _mtb_kv("Input tokens", f"{m.get('input_tokens_per_sec')} tok/s"),
        _mtb_kv("Output tokens", f"{m.get('output_tokens_per_sec')} tok/s"),
        _mtb_kv("Input TPM", _fmt_int(m.get("input_tpm"))),
        _mtb_kv("Output TPM", _fmt_int(m.get("output_tpm"))),
        _mtb_kv("Peak TPM", _fmt_int(m.get("peak_tpm"))),
        _mtb_bar(),
        _mtb_title("TTFT"),
        _mtb_bar(),
        _mtb_kv("avg", _fmt_s_from_ms(ttft.get("avg"))),
        _mtb_kv("p50", _fmt_s_from_ms(ttft.get("p50"))),
        _mtb_kv("p75", _fmt_s_from_ms(ttft.get("p75"))),
        _mtb_kv("p90", _fmt_s_from_ms(ttft.get("p90"))),
        _mtb_kv("p95", _fmt_s_from_ms(ttft.get("p95"))),
        _mtb_kv("p99", _fmt_s_from_ms(ttft.get("p99"))),
        _mtb_bar(),
        _mtb_title("LATENCY (end-to-end)"),
        _mtb_bar(),
        _mtb_kv("avg", _fmt_s_from_ms(lat.get("avg"))),
        _mtb_kv("p50", _fmt_s_from_ms(lat.get("p50"))),
        _mtb_kv("p75", _fmt_s_from_ms(lat.get("p75"))),
        _mtb_kv("p90", _fmt_s_from_ms(lat.get("p90"))),
        _mtb_kv("p95", _fmt_s_from_ms(lat.get("p95"))),
        _mtb_kv("p99", _fmt_s_from_ms(lat.get("p99"))),
        _mtb_bar(),
        _mtb_title("TPOT (time per output token)"),
        _mtb_bar(),
        _mtb_kv("avg", _fmt_ms(tpot.get("avg"))),
        _mtb_kv("p50", _fmt_ms(tpot.get("p50"))),
        _mtb_kv("p75", _fmt_ms(tpot.get("p75"))),
        _mtb_kv("p90", _fmt_ms(tpot.get("p90"))),
        _mtb_kv("p95", _fmt_ms(tpot.get("p95"))),
        _mtb_kv("p99", _fmt_ms(tpot.get("p99"))),
        _mtb_bar(),
        _mtb_title("ITL (inter-token latency)"),
        _mtb_bar(),
        _mtb_kv("avg", _fmt_ms(itl.get("avg"))),
        _mtb_kv("p50", _fmt_ms(itl.get("p50"))),
        _mtb_kv("p75", _fmt_ms(itl.get("p75"))),
        _mtb_kv("p90", _fmt_ms(itl.get("p90"))),
        _mtb_kv("p95", _fmt_ms(itl.get("p95"))),
        _mtb_kv("p99", _fmt_ms(itl.get("p99"))),
        _mtb_bar(),
        _mtb_title("PER-ROUND BREAKDOWN"),
        _mtb_bar(),
        "|" + " Round   Reqs   TTFT avg    Lat avg     Cache".ljust(_MTB_WIDTH) + "|",
        "|" + " " + "-" * (_MTB_WIDTH - 2) + " " + "|",
    ]
    by_turn = m.get("cache_hit_by_turn") or {}
    for turn_no, info in sorted(by_turn.items(), key=lambda x: int(x[0])):
        row = (
            f" {str(int(turn_no) - 1):>5}  {str(info.get('requests')):>5}  "
            f"{_fmt_s_from_ms(info.get('ttft_avg_ms')):>9}  "
            f"{_fmt_s_from_ms(info.get('latency_avg_ms')):>9}  "
            f"{info.get('cache_hit_rate_pct')}%"
        )
        lines.append("|" + row.ljust(_MTB_WIDTH) + "|")
    if not by_turn:
        lines.append("|" + " (no rounds)".ljust(_MTB_WIDTH) + "|")
    lines.append(_mtb_bar())
    return "\n".join(lines)


def _pct_sorted(sorted_vals: list[float], p: float) -> float | None:
    if not sorted_vals:
        return None
    if len(sorted_vals) == 1:
        return float(sorted_vals[0])
    k = (len(sorted_vals) - 1) * (p / 100.0)
    lo = int(math.floor(k))
    hi = int(math.ceil(k))
    if lo == hi:
        return float(sorted_vals[lo])
    w = k - lo
    return float(sorted_vals[lo] * (1 - w) + sorted_vals[hi] * w)


def _hist_bins(values: list[float], n_bins: int = 14) -> dict[str, Any]:
    if not values:
        return {"bins": [], "counts": [], "p50": None, "p90": None, "p95": None, "p99": None}
    xs = sorted(float(v) for v in values)
    lo, hi = xs[0], xs[-1]
    if hi <= lo:
        hi = lo + 1.0
    width = (hi - lo) / n_bins
    edges = [lo + i * width for i in range(n_bins + 1)]
    counts = [0] * n_bins
    for v in xs:
        idx = min(n_bins - 1, int((v - lo) / width)) if width > 0 else 0
        counts[idx] += 1
    return {
        "bins": [round(e, 3) for e in edges[:-1]],
        "counts": counts,
        "p50": _pct_sorted(xs, 50),
        "p90": _pct_sorted(xs, 90),
        "p95": _pct_sorted(xs, 95),
        "p99": _pct_sorted(xs, 99),
    }


def build_chart_payload(report: dict[str, Any]) -> dict[str, Any]:
    """从 sessions 明细构造与 StreamBench 同类的图表数据（非 1:1 协议兼容）。"""
    sessions = report.get("sessions") or []
    m = report.get("metrics") or {}
    events: list[dict[str, Any]] = []
    for s in sessions:
        for t in s.get("turns") or []:
            t0 = t.get("t_start_s")
            t1 = t.get("t_end_s")
            if t0 is None or t1 is None:
                continue
            usage = t.get("usage") or {}
            events.append(
                {
                    "t0": float(t0),
                    "t1": float(t1),
                    "ok": bool(t.get("ok")),
                    "stream": bool(t.get("stream")),
                    "ttft": t.get("ttft_ms"),
                    "e2e": t.get("e2e_ms"),
                    "tpot": t.get("tpot_ms"),
                    "prompt": int(usage.get("prompt_tokens") or 0),
                    "completion": int(usage.get("completion_tokens") or 0),
                    "cached": int(usage.get("cached_tokens") or 0),
                    "turn": int(t.get("turn") or 0),
                }
            )

    ttfts = [float(e["ttft"]) for e in events if e.get("ttft") is not None]
    e2es = [float(e["e2e"]) for e in events if e.get("e2e") is not None]
    tpots = [float(e["tpot"]) for e in events if e.get("tpot") is not None]
    ttft_stream = [
        float(e["ttft"])
        for e in events
        if e.get("stream") and e.get("ttft") is not None
    ]
    ttft_non = [
        float(e["e2e"])
        for e in events
        if (not e.get("stream")) and e.get("e2e") is not None
    ]
    e2e_stream = [
        float(e["e2e"]) for e in events if e.get("stream") and e.get("e2e") is not None
    ]
    e2e_non = [
        float(e["e2e"])
        for e in events
        if (not e.get("stream")) and e.get("e2e") is not None
    ]
    tpot_stream = [
        float(e["tpot"])
        for e in events
        if e.get("stream") and e.get("tpot") is not None
    ]
    tpot_non = [
        float(e["tpot"])
        for e in events
        if (not e.get("stream")) and e.get("tpot") is not None
    ]

    scatter = [
        {
            "tMs": round(e["t0"] * 1000, 3),
            "ttftMs": None if e["ttft"] is None else round(float(e["ttft"]), 3),
            "e2eMs": None if e["e2e"] is None else round(float(e["e2e"]), 3),
            "ok": e["ok"],
            "stream": e["stream"],
            "turn": e["turn"],
        }
        for e in events
    ]

    max_t = max((e["t1"] for e in events), default=0.0)
    n_bins = max(1, int(math.ceil(max_t)) + 1)
    # 1s 桶：完成时刻计入 rpm/rps；在途=未结束数
    finish_ok = [0] * n_bins
    finish_fail = [0] * n_bins
    tok_in = [0.0] * n_bins
    tok_out = [0.0] * n_bins
    for e in events:
        bi = min(n_bins - 1, max(0, int(e["t1"])))
        if e["ok"]:
            finish_ok[bi] += 1
        else:
            finish_fail[bi] += 1
        tok_in[bi] += e["prompt"]
        tok_out[bi] += e["completion"]

    rate_series = []
    inflight_series = []
    outcome_series = []
    tokens_series = []
    for i in range(n_bins):
        t_s = float(i)
        # 滑动 10s 窗口估 RPM / RPS（完成请求）
        w0 = max(0, i - 9)
        done = sum(finish_ok[w0 : i + 1]) + sum(finish_fail[w0 : i + 1])
        win = float(i - w0 + 1)
        rps = done / win
        rpm = rps * 60.0
        inflight = sum(1 for e in events if e["t0"] <= t_s < e["t1"])
        rate_series.append(
            {"tS": t_s, "rpm": round(rpm, 3), "rps": round(rps, 4), "dispatchRpm": None}
        )
        inflight_series.append({"tS": t_s, "v": inflight})
        outcome_series.append(
            {"tS": t_s, "ok": finish_ok[i], "fail": finish_fail[i]}
        )
        tokens_series.append(
            {
                "tS": t_s,
                "in": round(tok_in[i], 1),
                "out": round(tok_out[i], 1),
                "v": round(tok_in[i] + tok_out[i], 1),
            }
        )

    def _stat(vals: list[float]) -> dict[str, float | None]:
        if not vals:
            return {
                "min": None,
                "avg": None,
                "p50": None,
                "p90": None,
                "p95": None,
                "p99": None,
                "max": None,
            }
        xs = sorted(vals)
        return {
            "min": round(xs[0], 3),
            "avg": round(sum(xs) / len(xs), 3),
            "p50": round(_pct_sorted(xs, 50) or 0, 3),
            "p90": round(_pct_sorted(xs, 90) or 0, 3),
            "p95": round(_pct_sorted(xs, 95) or 0, 3),
            "p99": round(_pct_sorted(xs, 99) or 0, 3),
            "max": round(xs[-1], 3),
        }

    def _avg(vals: list[float]) -> float | None:
        return None if not vals else round(sum(vals) / len(vals), 3)

    by_turn = m.get("cache_hit_by_turn") or {}
    turn_rows = []
    for turn_no, info in sorted(by_turn.items(), key=lambda x: int(x[0])):
        turn_rows.append(
            {
                "turn": int(turn_no),
                "cache_hit_rate_pct": info.get("cache_hit_rate_pct"),
                "ttft_avg_ms": info.get("ttft_avg_ms"),
                "latency_avg_ms": info.get("latency_avg_ms"),
                "requests": info.get("requests"),
            }
        )

    return {
        "ttftHist": _hist_bins(ttfts),
        "scatter": scatter,
        "rateSeries": rate_series,
        "inflightSeries": inflight_series,
        "outcomeSeries": outcome_series,
        "tokensSeries": tokens_series,
        "streamVs": [
            {
                "metric": "TTFT/首包(ms)",
                "stream": _avg(ttft_stream),
                "nonStream": _avg(ttft_non),
            },
            {
                "metric": "E2E(ms)",
                "stream": _avg(e2e_stream),
                "nonStream": _avg(e2e_non),
            },
            {
                "metric": "TPOT(ms)",
                "stream": _avg(tpot_stream),
                "nonStream": _avg(tpot_non),
            },
        ],
        "percentiles": [
            {"metric": "ttft", **_stat(ttfts)},
            {"metric": "e2e", **_stat(e2es)},
            {"metric": "tpot", **_stat(tpots)},
        ],
        "perRound": turn_rows,
        "summary": {
            "totalRequests": len(events),
            "successRate": m.get("success_rate_pct"),
            "rps": m.get("rps"),
            "rpsSteady": m.get("rps_steady"),
            "cacheSteady": m.get("cache_hit_rate_steady_pct"),
            "durationS": m.get("duration_seconds"),
        },
    }


def render_html(report: dict[str, Any], path: Path) -> None:
    m = report["metrics"]
    color = "#067d3c" if m["scenario_compliant"] else "#b42318"
    base = m.get("baseline") or {}
    base_color = "#067d3c" if base.get("passed") else "#b54708"
    thr = base.get("thresholds") or {}
    ok_c = "#067d3c"
    bad_c = "#b42318"
    charts = build_chart_payload(report)
    charts_json = json.dumps(charts, ensure_ascii=False).replace("</", "<\\/")
    if ECHARTS_JS.is_file():
        echarts_inline = ECHARTS_JS.read_text(encoding="utf-8").replace(
            "</script>", "<\\/script>"
        )
        # 内联 UMD：把入口 this 换成 window，避免部分预览环境 this===undefined
        echarts_inline = echarts_inline.replace(
            "}(this,(function(t)", "}(window,(function(t)", 1
        )
        echarts_tag = (
            f"<script>\n{echarts_inline}\n"
            "window.echarts = window.echarts || "
            "(typeof globalThis !== 'undefined' ? globalThis.echarts : null);\n"
            "</script>"
        )
    else:
        echarts_tag = (
            '<script src="https://cdn.jsdelivr.net/npm/echarts@5.5.1/dist/echarts.min.js"></script>'
        )

    def tone(passed: bool | None) -> str:
        if passed is None:
            return ""
        return f"color:{ok_c};font-weight:700" if passed else f"color:{bad_c};font-weight:700"

    def mark(passed: bool | None) -> str:
        if passed is None:
            return "—"
        return "达标" if passed else "未达标"

    def fmt_pct(block: dict[str, Any] | None) -> str:
        if not block:
            return "-"
        return (
            f"avg={block.get('avg')} · "
            f"p50={block.get('p50')} · p75={block.get('p75')} · "
            f"p90={block.get('p90')} · p95={block.get('p95')} · p99={block.get('p99')}"
        )

    rps_ok = base.get("rps_ok")
    ttft_ok = base.get("ttft_p50_ok")
    ttft_p95_ok = base.get("ttft_p95_ok")
    tpot_ok = base.get("tpot_p50_ok")
    tpot_p95_ok = base.get("tpot_p95_ok")
    cache_ok = base.get("cache_steady_ok")
    rps_source = base.get("rps_source") or m.get("rps_baseline_source") or "full"
    rps_shown = (
        m.get("rps_for_baseline")
        if m.get("rps_for_baseline") is not None
        else (m.get("rps_steady") if rps_source == "steady" else m.get("rps"))
    )
    rps_label = "全时段" if rps_source == "full" else "稳态"
    ttft_scored = (m.get("ttft_ms") or {}).get("p50") is not None
    ttft_p95_scored = (m.get("ttft_ms") or {}).get("p95") is not None
    tpot_scored = bool(base.get("tpot_scored"))
    tpot_p95_scored = bool(
        tpot_scored and (m.get("tpot_ms") or {}).get("p95") is not None
    )

    baseline_rows = [
        (
            f"吞吐 rps（判定用：{rps_label}）",
            f"实际 {rps_shown} · 阈值 ≥ {thr.get('rps_min', BASELINE_RPS_MIN)}"
            + (
                f"（全时段 {m.get('rps')} · 稳态 {m.get('rps_steady')}，"
                f"爬坡后样本 {m.get('steady_requests')}/{m.get('total_requests')}）"
                if m.get("rps_steady") is not None
                else ""
            ),
            rps_ok,
        ),
        (
            "TTFT P50",
            f"实际 {((m.get('ttft_ms') or {}).get('p50'))} ms · "
            f"阈值 ≤ {thr.get('ttft_p50_ms_max', BASELINE_TTFT_P50_MS_MAX)} ms",
            ttft_ok if ttft_scored else None,
        ),
        (
            "TTFT P95",
            f"实际 {((m.get('ttft_ms') or {}).get('p95'))} ms · "
            f"阈值 < {thr.get('ttft_p95_ms_max', BASELINE_TTFT_P95_MS_MAX)} ms",
            ttft_p95_ok if ttft_p95_scored else None,
        ),
        (
            "TPOT P50",
            f"实际 {((m.get('tpot_ms') or {}).get('p50'))} ms · "
            f"阈值 < {thr.get('tpot_p50_ms_max', BASELINE_TPOT_P50_MS_MAX)} ms"
            + (
                f"（平均输出 {m.get('avg_output_length')} tok，未达 {int(OUTPUT_MIN_FOR_TPOT)}，不计入）"
                if not tpot_scored
                else ""
            ),
            tpot_ok if tpot_scored else None,
        ),
        (
            "TPOT P95",
            f"实际 {((m.get('tpot_ms') or {}).get('p95'))} ms · "
            f"阈值 ≤ {thr.get('tpot_p95_ms_max', BASELINE_TPOT_P95_MS_MAX)} ms"
            + (
                f"（平均输出 {m.get('avg_output_length')} tok，未达 {int(OUTPUT_MIN_FOR_TPOT)}，不计入）"
                if not tpot_p95_scored
                else ""
            ),
            tpot_p95_ok if tpot_p95_scored else None,
        ),
        (
            "稳态缓存命中率",
            f"实际 {m.get('cache_hit_rate_steady_pct')}% · "
            f"阈值 ≥ {thr.get('cache_steady_pct_min', BASELINE_CACHE_STEADY_PCT_MIN)}%",
            cache_ok,
        ),
    ]
    baseline_table = "".join(
        "<tr>"
        f"<th>{html.escape(name)}</th>"
        f"<td>{html.escape(detail)}</td>"
        f"<td style='{tone(passed)}'>{mark(passed)}</td>"
        "</tr>"
        for name, detail, passed in baseline_rows
    )

    rows = []
    for s in report.get("sessions") or []:
        result = s.get("result")
        if not result:
            result = "PASS" if s.get("ok") else "FAIL"
        if result == "PASS":
            result_cell = "<td style='color:#067d3c;font-weight:700'>PASS</td>"
        elif result == "ABORT":
            result_cell = "<td style='color:#8a5a00;font-weight:700'>ABORT</td>"
        else:
            result_cell = "<td style='color:#b42318;font-weight:700'>FAIL</td>"
        reason = s.get("stop_reason") or s.get("error") or ""
        rows.append(
            "<tr>"
            f"<td>{s.get('session_idx')}</td>"
            f"{result_cell}"
            f"<td>{'Y' if s.get('stream') else 'N'}</td>"
            f"<td>{s.get('prompt_tokens_turn1')}</td>"
            f"<td>{s.get('cached_tokens_turn1')}</td>"
            f"<td>{None if s.get('ttft_ms_turn1') is None else round(s['ttft_ms_turn1'], 1)}</td>"
            f"<td>{None if s.get('e2e_ms_turn1') is None else round(s['e2e_ms_turn1'], 1)}</td>"
            f"<td>{None if s.get('tpot_ms_turn1') is None else round(s['tpot_ms_turn1'], 2)}</td>"
            f"<td>{html.escape(str(reason))}</td>"
            "</tr>"
        )
    turn_rows = []
    for turn_no, info in sorted(
        (m.get("cache_hit_by_turn") or {}).items(), key=lambda x: int(x[0])
    ):
        turn_rows.append(
            "<tr>"
            f"<td>{turn_no}</td>"
            f"<td>{info.get('requests')}</td>"
            f"<td>{info.get('ok')}</td>"
            f"<td>{info.get('prompt_tokens')}</td>"
            f"<td>{info.get('cached_tokens')}</td>"
            f"<td>{info.get('cache_hit_rate_pct')}%</td>"
            "</tr>"
        )

    pct_names = {"ttft": "TTFT（流式）", "e2e": "E2E 延迟", "tpot": "TPOT"}
    pct_rows = []
    for r in charts.get("percentiles") or []:
        pct_rows.append(
            "<tr>"
            f"<td>{html.escape(pct_names.get(r.get('metric'), str(r.get('metric'))))}</td>"
            + "".join(
                f"<td>{'—' if r.get(k) is None else round(float(r[k]), 1)}</td>"
                for k in ("min", "avg", "p50", "p90", "p95", "p99", "max")
            )
            + "</tr>"
        )

    doc = f"""<!doctype html>
<html lang="zh-CN"><head><meta charset="utf-8"/>
<title>Kimi-K3 32k 压测报告</title>
<style>
body{{font-family:ui-sans-serif,system-ui,sans-serif;margin:24px;background:#f7f5f2;color:#1b1b1b}}
.card{{background:#fff;border:1px solid #e6e1da;border-radius:12px;padding:16px;margin:12px 0}}
table{{width:100%;border-collapse:collapse;font-size:13px}}
th,td{{border-bottom:1px solid #eee;padding:6px 8px;text-align:left}}
th{{background:#faf8f5}}.meta{{color:#555;line-height:1.6}}
pre.mtb{{background:#1b1b1b;color:#f5f5f5;padding:14px;border-radius:8px;overflow:auto;font-size:12px;line-height:1.35}}
.charts{{display:grid;grid-template-columns:repeat(auto-fit,minmax(340px,1fr));gap:12px}}
.chart-card{{background:#fff;border:1px solid #e6e1da;border-radius:12px;padding:12px 14px}}
.chart-card h4{{margin:0 0 8px;font-size:14px;font-weight:600}}
.chart-box{{width:100%;height:280px}}
.hint{{font-size:12px;color:#777;margin:0 0 10px}}
</style></head><body>
<h1>Kimi-K3 32k 标准场景压测报告</h1>
<div class="meta">
  测试对象：{html.escape(report['supplier_name'])}<br/>
  Model：{html.escape(report['model'])} · Base：{html.escape(report['base_url'])}<br/>
  参数：init≈{TARGET_INPUT_TOKENS}/sample,
  output≈{MAX_OUTPUT_TOKENS}/sample,
  turns={html.escape(str(report['config'].get('turns') or report['config'].get('turns_mode')))},
  sessions={report['config']['sessions']},
  max_inflight={html.escape(str(report['config'].get('inflight_label') or report['config']['concurrency']))},
  arrival={report['config'].get('arrival_rate_start')}→{report['config'].get('arrival_rate_end')} /s,
  ramp={report['config'].get('ramp_duration_seconds')}s,
  turn_interval={html.escape(str(report['config'].get('turn_interval') if report['config'].get('turn_interval') is not None else report['config'].get('turn_interval_mode')))}<br/>
  时间：{html.escape(report['generated_at'])}
</div>
<section class="card">
  <h3>BENCHMARK RESULTS</h3>
  <pre class="mtb">{html.escape(report.get('mtb_text') or '')}</pre>
</section>
<section class="card">
  <h2 style="color:{color}">{'场景合规：通过' if m['scenario_compliant'] else '场景合规：未通过'}</h2>
  <h3 style="color:{base_color}">参考基线：{'通过' if base.get('passed') else '未达标 / 需排查'}</h3>
  <p>{html.escape('；'.join(m.get('notes') or []))}</p>
  <h4>基线对照</h4>
  <table>
    <thead><tr><th>指标</th><th>实际 / 阈值</th><th>判定</th></tr></thead>
    <tbody>{baseline_table}</tbody>
  </table>
  <h4>汇总</h4>
  <table>
    <tr><th>总请求 / 时长</th><td>{m.get('total_requests')} 成功请求 / {m.get('duration_seconds')} s{f"（失败 {m.get('failed_requests')} 次不计入）" if m.get('failed_requests') else ""}</td></tr>
    <tr><th>成功率</th><td>{m['success_rate_pct']}%（成功 {m['successful_sessions']} · 失败 {m.get('failed_sessions')} · 提前停 {m.get('aborted_sessions', 0)} / 共 {m['total_sessions']} sessions）</td></tr>
    <tr><th>输入 tokens P50</th><td>{m['prompt_tokens_turn1']['p50']}（区间 {INPUT_MIN}~{INPUT_MAX}，目标≈{TARGET_INPUT_TOKENS}）</td></tr>
    <tr><th>平均输出</th><td>{m.get('avg_output_length')} tok（目标≈{TARGET_OUTPUT_TOKENS}）</td></tr>
    <tr><th>Stop reason</th><td>{html.escape(str(m.get('stop_reason') or 'all_sessions_completed'))}</td></tr>
    <tr><th>吞吐</th>
      <td style="{tone(rps_ok)}">{m['rps']} rps
      （{mark(rps_ok)}，阈值 ≥ {thr.get('rps_min', BASELINE_RPS_MIN)}）</td></tr>
    <tr><th>Token 吞吐</th><td>in {m.get('input_tokens_per_sec')} tok/s · out {m.get('output_tokens_per_sec')} tok/s</td></tr>
    <tr><th>缓存命中率</th>
      <td style="{tone(cache_ok)}">整体 {m['cache_hit_rate_pct']}% · 稳态(turn≥2) {m.get('cache_hit_rate_steady_pct')}%
      （{mark(cache_ok)}，阈值 ≥ {thr.get('cache_steady_pct_min', BASELINE_CACHE_STEADY_PCT_MIN)}%）</td></tr>
    <tr><th>TTFT</th>
      <td style="{tone(ttft_ok if ttft_scored else None)}">{html.escape(fmt_pct(m.get('ttft_ms')))} ms
      （P50 {mark(ttft_ok if ttft_scored else None)} ≤ {thr.get('ttft_p50_ms_max', BASELINE_TTFT_P50_MS_MAX)} ·
      P95 {mark(ttft_p95_ok if ttft_p95_scored else None)} &lt; {thr.get('ttft_p95_ms_max', BASELINE_TTFT_P95_MS_MAX)}）</td></tr>
    <tr><th>Latency</th><td>{html.escape(fmt_pct(m.get('e2e_latency_ms')))} ms</td></tr>
    <tr><th>TPOT</th>
      <td style="{tone(tpot_ok if tpot_scored else None)}">{html.escape(fmt_pct(m.get('tpot_ms')))} ms
      （P50 {mark(tpot_ok if tpot_scored else None)} &lt; {thr.get('tpot_p50_ms_max', BASELINE_TPOT_P50_MS_MAX)} ·
      P95 {mark(tpot_p95_ok if tpot_p95_scored else None)} ≤ {thr.get('tpot_p95_ms_max', BASELINE_TPOT_P95_MS_MAX)}）</td></tr>
    <tr><th>ITL</th><td>{html.escape(fmt_pct(m.get('itl_ms')))} ms</td></tr>
  </table>
</section>
<section class="card">
  <h3>图表（参考 StreamBench 类型）</h3>
  <p class="hint">由本 run 的 sessions/turns 明细推导：①TTFT 直方图 ②随时间散点 ③RPS/RPM
  ④在途并发 ⑤成败堆叠 ⑥token/s ⑦流式对比 ⑧分轮次缓存/延迟。图表库已内嵌（或回退 CDN）；用浏览器打开即可，无需重跑压测。</p>
  <div class="charts" id="chart-grid">
    <div class="chart-card"><h4>① TTFT 分布直方图</h4><div class="chart-box" id="c-ttft"></div></div>
    <div class="chart-card"><h4>② TTFT / E2E 随时间散点</h4><div class="chart-box" id="c-scatter"></div></div>
    <div class="chart-card"><h4>③ 实际 RPM &amp; RPS（10s 滑动）</h4><div class="chart-box" id="c-rate"></div></div>
    <div class="chart-card"><h4>④ 在途并发数</h4><div class="chart-box" id="c-inflight"></div></div>
    <div class="chart-card"><h4>⑤ 成功 / 失败（按完成秒）</h4><div class="chart-box" id="c-outcome"></div></div>
    <div class="chart-card"><h4>⑥ Token 吞吐（完成秒桶）</h4><div class="chart-box" id="c-tokens"></div></div>
    <div class="chart-card"><h4>⑦ 流式 vs 非流式（均值）</h4><div class="chart-box" id="c-stream"></div></div>
    <div class="chart-card"><h4>⑧ 分轮次缓存命中 &amp; TTFT</h4><div class="chart-box" id="c-round"></div></div>
  </div>
  <h4 style="margin-top:16px">延迟分位数表</h4>
  <table>
    <thead><tr><th>指标</th><th>min</th><th>avg</th><th>P50</th><th>P90</th><th>P95</th><th>P99</th><th>max</th></tr></thead>
    <tbody>{''.join(pct_rows)}</tbody>
  </table>
</section>
<section class="card">
  <h3>分轮次缓存命中</h3>
  <table>
    <thead><tr><th>turn</th><th>请求数</th><th>成功</th><th>prompt</th><th>cached</th><th>命中率</th></tr></thead>
    <tbody>{''.join(turn_rows)}</tbody>
  </table>
</section>
<section class="card">
  <h3>分会话明细（turn1 摘要）</h3>
  <table>
    <thead><tr><th>#</th><th>结果</th><th>stream</th><th>prompt</th><th>cached</th><th>TTFT</th><th>E2E</th><th>TPOT</th><th>stop_reason</th></tr></thead>
    <tbody>{''.join(rows)}</tbody>
  </table>
</section>
{echarts_tag}
<script>
window.__PERF_CHARTS = {charts_json};
(function () {{
  var D = window.__PERF_CHARTS || {{}};
  if (!window.echarts) {{
    var g = document.getElementById('chart-grid');
    if (g) g.insertAdjacentHTML('beforebegin',
      '<p style="color:#b42318">未能加载 ECharts，图表不可用（请确认 common/assets/echarts.min.js 存在后重跑生成报告）。</p>');
    return;
  }}
  var echarts = window.echarts;
  function axisSec() {{
    return {{ type: 'value', name: 't(s)', nameTextStyle: {{ fontSize: 11 }} }};
  }}
  function markP(hist) {{
    var lines = [];
    [['p50','#067d3c'],['p90','#b54708'],['p95','#b42318']].forEach(function (x) {{
      if (hist[x[0]] != null) lines.push({{
        xAxis: hist[x[0]], name: x[0], label: {{ formatter: x[0] }},
        lineStyle: {{ color: x[1], type: 'dashed' }}
      }});
    }});
    return lines;
  }}
  var charts = [];
  function mount(id, opt) {{
    var el = document.getElementById(id);
    if (!el) return;
    var c = echarts.init(el);
    c.setOption(opt);
    charts.push(c);
  }}
  var hist = D.ttftHist || {{ bins: [], counts: [] }};
  mount('c-ttft', {{
    tooltip: {{ trigger: 'axis' }},
    grid: {{ left: 48, right: 16, top: 28, bottom: 36 }},
    xAxis: {{ type: 'category', data: (hist.bins || []).map(function (b) {{ return Math.round(b); }}),
      name: 'TTFT ms', nameLocation: 'middle', nameGap: 24 }},
    yAxis: {{ type: 'value', name: 'count' }},
    series: [{{
      type: 'bar', data: hist.counts || [], itemStyle: {{ color: '#3d6b9a' }},
      markLine: {{ symbol: 'none', data: markP(hist) }}
    }}]
  }});
  var scOk = [], scBad = [];
  (D.scatter || []).forEach(function (p) {{
    var row = [p.tMs / 1000, p.ttftMs != null ? p.ttftMs : p.e2eMs, p.e2eMs];
    (p.ok ? scOk : scBad).push(row);
  }});
  mount('c-scatter', {{
    tooltip: {{ trigger: 'item', formatter: function (p) {{
      return 't=' + p.value[0].toFixed(1) + 's<br/>TTFT/首包=' + (p.value[1] == null ? '—' : Math.round(p.value[1])) +
        ' ms<br/>E2E=' + (p.value[2] == null ? '—' : Math.round(p.value[2])) + ' ms';
    }} }},
    legend: {{ data: ['成功', '失败'], top: 0 }},
    grid: {{ left: 52, right: 16, top: 28, bottom: 36 }},
    xAxis: axisSec(),
    yAxis: {{ type: 'value', name: 'ms', scale: true }},
    series: [
      {{ name: '成功', type: 'scatter', symbolSize: 6, data: scOk.map(function (r) {{ return [r[0], r[1]]; }}), itemStyle: {{ color: '#067d3c' }} }},
      {{ name: '失败', type: 'scatter', symbolSize: 7, data: scBad.map(function (r) {{ return [r[0], r[1]]; }}), itemStyle: {{ color: '#b42318' }} }}
    ]
  }});
  mount('c-rate', {{
    tooltip: {{ trigger: 'axis' }},
    legend: {{ data: ['RPS', 'RPM'], top: 0 }},
    grid: {{ left: 48, right: 48, top: 28, bottom: 36 }},
    xAxis: axisSec(),
    yAxis: [
      {{ type: 'value', name: 'rps' }},
      {{ type: 'value', name: 'rpm' }}
    ],
    series: [
      {{ name: 'RPS', type: 'line', showSymbol: false, data: (D.rateSeries || []).map(function (d) {{ return [d.tS, d.rps]; }}), itemStyle: {{ color: '#3d6b9a' }} }},
      {{ name: 'RPM', type: 'line', yAxisIndex: 1, showSymbol: false, data: (D.rateSeries || []).map(function (d) {{ return [d.tS, d.rpm]; }}), itemStyle: {{ color: '#b54708' }} }}
    ]
  }});
  mount('c-inflight', {{
    tooltip: {{ trigger: 'axis' }},
    grid: {{ left: 48, right: 16, top: 16, bottom: 36 }},
    xAxis: axisSec(),
    yAxis: {{ type: 'value', name: 'inflight', minInterval: 1 }},
    series: [{{ type: 'line', areaStyle: {{ opacity: 0.15 }}, showSymbol: false,
      data: (D.inflightSeries || []).map(function (d) {{ return [d.tS, d.v]; }}), itemStyle: {{ color: '#5a7d4e' }} }}]
  }});
  mount('c-outcome', {{
    tooltip: {{ trigger: 'axis' }},
    legend: {{ data: ['ok', 'fail'], top: 0 }},
    grid: {{ left: 48, right: 16, top: 28, bottom: 36 }},
    xAxis: axisSec(),
    yAxis: {{ type: 'value', minInterval: 1 }},
    series: [
      {{ name: 'ok', type: 'bar', stack: 'o', data: (D.outcomeSeries || []).map(function (d) {{ return [d.tS, d.ok]; }}), itemStyle: {{ color: '#067d3c' }} }},
      {{ name: 'fail', type: 'bar', stack: 'o', data: (D.outcomeSeries || []).map(function (d) {{ return [d.tS, d.fail]; }}), itemStyle: {{ color: '#b42318' }} }}
    ]
  }});
  mount('c-tokens', {{
    tooltip: {{ trigger: 'axis' }},
    legend: {{ data: ['in', 'out'], top: 0 }},
    grid: {{ left: 56, right: 16, top: 28, bottom: 36 }},
    xAxis: axisSec(),
    yAxis: {{ type: 'value', name: 'tok/s 桶' }},
    series: [
      {{ name: 'in', type: 'line', showSymbol: false, data: (D.tokensSeries || []).map(function (d) {{ return [d.tS, d.in]; }}), itemStyle: {{ color: '#3d6b9a' }} }},
      {{ name: 'out', type: 'line', showSymbol: false, data: (D.tokensSeries || []).map(function (d) {{ return [d.tS, d.out]; }}), itemStyle: {{ color: '#b54708' }} }}
    ]
  }});
  var sv = D.streamVs || [];
  mount('c-stream', {{
    tooltip: {{ trigger: 'axis' }},
    legend: {{ data: ['stream', 'nonStream'], top: 0 }},
    grid: {{ left: 56, right: 16, top: 28, bottom: 48 }},
    xAxis: {{ type: 'category', data: sv.map(function (r) {{ return r.metric; }}), axisLabel: {{ interval: 0, rotate: 20 }} }},
    yAxis: {{ type: 'log', name: 'ms (log)' }},
    series: [
      {{ name: 'stream', type: 'bar', data: sv.map(function (r) {{ return r.stream; }}), itemStyle: {{ color: '#3d6b9a' }} }},
      {{ name: 'nonStream', type: 'bar', data: sv.map(function (r) {{ return r.nonStream; }}), itemStyle: {{ color: '#8a6a3d' }} }}
    ]
  }});
  var pr = D.perRound || [];
  mount('c-round', {{
    tooltip: {{ trigger: 'axis' }},
    legend: {{ data: ['cache%', 'TTFT avg'], top: 0 }},
    grid: {{ left: 48, right: 48, top: 28, bottom: 36 }},
    xAxis: {{ type: 'category', data: pr.map(function (r) {{ return 'T' + r.turn; }}) }},
    yAxis: [
      {{ type: 'value', name: 'cache%', max: 100 }},
      {{ type: 'value', name: 'TTFT ms' }}
    ],
    series: [
      {{ name: 'cache%', type: 'bar', data: pr.map(function (r) {{ return r.cache_hit_rate_pct; }}), itemStyle: {{ color: '#5a7d4e' }} }},
      {{ name: 'TTFT avg', type: 'line', yAxisIndex: 1, data: pr.map(function (r) {{ return r.ttft_avg_ms; }}), itemStyle: {{ color: '#b54708' }} }}
    ]
  }});
  window.addEventListener('resize', function () {{ charts.forEach(function (c) {{ c.resize(); }}); }});
}})();
</script>
{html_report_footer(
    purpose=purpose_for("Kimi-K3 32k 压测"),
    run_id=str(report.get("run_id") or "—"),
)}
</body></html>
"""
    path.write_text(doc, encoding="utf-8")



def main() -> int:
    parser = argparse.ArgumentParser(
        description="kimi-k3 32k 标准场景压测（建议在功能检测之后执行）",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "运行模式:\n"
            "  --dry-run  不发真实请求，本地桩数据演练（零费用）\n"
            "  --smoke    轻量冒烟（少量会话/短爬坡）；真实调用无需 --yes\n"
            "  --yes      确认产生费用；仅完整模式需要，缺少则退出\n"
            "\n"
            "示例:\n"
            "  python3 test_kimi_k3_perf_32k.py --dry-run\n"
            "  SUPPLIER_NAME='your-name' API_KEY='sk-XXXX' \\\n"
            "    BASE_URL='https://your-gateway.example/v1' \\\n"
            "    python3 test_kimi_k3_perf_32k.py --smoke\n"
            "  SUPPLIER_NAME='your-name' API_KEY='sk-XXXX' \\\n"
            "    BASE_URL='https://your-gateway.example/v1' \\\n"
            "    python3 test_kimi_k3_perf_32k.py --yes\n"
        ),
    )
    parser.add_argument(
        "--api-key",
        default=None,
        help="网关密钥（等价于环境变量 API_KEY；真实跑测必填）",
    )
    parser.add_argument(
        "--base-url",
        default=None,
        help=f"OpenAI 兼容 Base（等价于 BASE_URL；默认 {DEFAULT_BASE_URL}）",
    )
    parser.add_argument(
        "--supplier-name",
        default=None,
        help="结果子目录名（等价于 SUPPLIER_NAME；默认 unknown）",
    )
    parser.add_argument("--model", default=None, help="模型（也可设 MODEL；默认 kimi-k3）")
    parser.add_argument("--out-dir", default=str(RESULTS_DIR / "kimi-k3-perf-32k"))
    parser.add_argument("--sessions", type=int, default=None, help="多轮会话数（默认 360 / smoke 4；若报告提示会话池耗尽未达标，调大后重跑）")
    parser.add_argument(
        "--concurrency",
        type=int,
        default=None,
        help="客户端最大在途会话数，0=不限制（完整模式默认 0；MTB 无固定并发）",
    )
    parser.add_argument(
        "--turns",
        type=int,
        default=None,
        help="每会话固定轮次；默认按 num-rounds 分布采样（avg≈30.2），smoke=3",
    )
    parser.add_argument(
        "--arrival-rate-start",
        type=float,
        default=None,
        help="开环到达率起点（会话/秒，默认 0.08）",
    )
    parser.add_argument(
        "--arrival-rate-end",
        type=float,
        default=None,
        help="开环到达率终点（会话/秒，默认 1.0）",
    )
    parser.add_argument(
        "--ramp-duration-seconds",
        type=float,
        default=None,
        help="到达率爬坡时长（默认 600s；smoke=15s）",
    )
    parser.add_argument(
        "--turn-interval",
        type=float,
        default=None,
        help="固定轮间等待秒数；默认按 turn-interval 分布采样（avg≈18.6）",
    )
    parser.add_argument("--tpm-start", type=float, default=None)
    parser.add_argument("--tpm-end", type=float, default=None)
    parser.add_argument(
        "--limit-tpm",
        action=argparse.BooleanOptionalAction,
        default=None,
        help="TPM 令牌桶匀速爬坡控压（完整模式默认开启；--no-limit-tpm 关闭）",
    )
    parser.add_argument(
        "--target-tpm",
        type=float,
        default=None,
        help=(
            f"近 60s 滑窗输入 TPM（Peak TPM 口径）达到该值则结束（Stop reason=target_tpm_reached；"
            f"完整模式默认 {DEFAULT_TARGET_TPM:,.0f}；0 关闭）"
        ),
    )
    parser.add_argument(
        "--ttft-sla-ms",
        type=float,
        default=None,
        help=(
            f"TTFT P50 超过该毫秒则结束（Stop reason=ttft_sla_exceeded；"
            f"完整模式默认 {DEFAULT_TTFT_SLA_MS:.0f}；0 关闭）"
        ),
    )
    parser.add_argument(
        "--max-requests",
        type=int,
        default=None,
        help=(
            f"兜底请求上限（完整模式默认 {DEFAULT_MAX_REQUESTS}；"
            f"smoke={SMOKE_MAX_REQUESTS}；0 关闭）"
        ),
    )
    parser.add_argument(
        "--target-input",
        type=int,
        default=None,
        help="固定首轮 init tokens；默认按 init-prompt-length 分布采样",
    )
    parser.add_argument("--chars-per-token", type=float, default=4.0, help="构造 pad 时的粗估比")
    parser.add_argument("--stream-pct", type=int, default=STREAM_PCT)
    parser.add_argument("--seed", type=int, default=42, help="分布采样随机种子")
    parser.add_argument(
        "--smoke",
        action="store_true",
        help="冒烟：少量会话/短爬坡；真实调用无需 --yes",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="不发真实 HTTP，用本地桩数据走完整流程（零费用）",
    )
    parser.add_argument(
        "--yes",
        action="store_true",
        help="确认产生费用；仅完整模式需要（非 dry-run/非 smoke 时缺少则退出）",
    )
    args = parser.parse_args()
    apply_runtime_env(
        api_key=args.api_key,
        base_url=args.base_url,
        supplier_name=args.supplier_name,
        model=args.model,
    )

    model = args.model or get_model()
    sample_dists = not args.smoke
    is_light = args.smoke or args.dry_run
    if args.smoke:
        sessions_n = args.sessions or SMOKE_SESSIONS
        concurrency = SMOKE_CONCURRENCY if args.concurrency is None else args.concurrency
        tpm_start = args.tpm_start or SMOKE_TPM_START
        tpm_end = args.tpm_end or SMOKE_TPM_END
        turns_fixed: int | None = args.turns if args.turns is not None else SMOKE_TURNS
        arrival_start = args.arrival_rate_start or SMOKE_ARRIVAL_RATE_START
        arrival_end = args.arrival_rate_end or SMOKE_ARRIVAL_RATE_END
        ramp_s = args.ramp_duration_seconds or SMOKE_RAMP_SECONDS
        turn_interval_fixed: float | None = (
            SMOKE_TURN_INTERVAL if args.turn_interval is None else args.turn_interval
        )
        init_fixed: int | None = args.target_input or TARGET_INPUT_TOKENS
        max_requests = (
            None
            if args.max_requests == 0
            else (args.max_requests if args.max_requests is not None else SMOKE_MAX_REQUESTS)
        )
        sample_dists = False
    else:
        sessions_n = args.sessions or DEFAULT_SESSIONS
        concurrency = DEFAULT_CONCURRENCY if args.concurrency is None else args.concurrency
        tpm_start = args.tpm_start or DEFAULT_TPM_START
        tpm_end = args.tpm_end or DEFAULT_TPM_END
        turns_fixed = args.turns
        arrival_start = args.arrival_rate_start or DEFAULT_ARRIVAL_RATE_START
        arrival_end = args.arrival_rate_end or DEFAULT_ARRIVAL_RATE_END
        ramp_s = args.ramp_duration_seconds or DEFAULT_RAMP_SECONDS
        turn_interval_fixed = args.turn_interval
        init_fixed = args.target_input
        if args.max_requests == 0:
            max_requests = None
        elif args.max_requests is not None:
            max_requests = args.max_requests
        elif is_light:
            max_requests = None
        else:
            max_requests = DEFAULT_MAX_REQUESTS

    if args.limit_tpm is not None:
        limit_tpm = args.limit_tpm
    else:
        limit_tpm = not is_light

    if args.target_tpm is not None:
        target_tpm = None if args.target_tpm <= 0 else args.target_tpm
    elif is_light:
        target_tpm = None
    else:
        target_tpm = DEFAULT_TARGET_TPM

    if args.ttft_sla_ms is not None:
        ttft_sla_ms = None if args.ttft_sla_ms <= 0 else args.ttft_sla_ms
    elif is_light:
        ttft_sla_ms = None
    else:
        ttft_sla_ms = DEFAULT_TTFT_SLA_MS

    inflight = inflight_label(concurrency, sessions_n)

    turns_label = (
        str(turns_fixed)
        if turns_fixed is not None
        else f"sample(avg≈{DIST_NUM_ROUNDS['avg']})"
    )
    interval_label = (
        f"{turn_interval_fixed}s"
        if turn_interval_fixed is not None
        else f"sample(avg≈{DIST_TURN_INTERVAL['avg']}s)"
    )
    init_label = (
        str(init_fixed)
        if init_fixed is not None
        else f"sample(avg≈{DIST_INIT_PROMPT['avg']})"
    )

    print("Kimi-K3 32k 压测")
    print(f"  名称       : {get_supplier_name()}")
    print(f"  Base URL   : {get_base_url()}")
    print(f"  Model      : {model}")
    print(f"  sessions   : {sessions_n} × turns={turns_label} · inflight={inflight}")
    print(f"  arrival    : {arrival_start} → {arrival_end} sess/s · ramp={ramp_s}s")
    print(f"  turn wait  : {interval_label}")
    out_label = (
        f"sample(avg={DIST_OUTPUT['avg']})" if sample_dists else str(MAX_OUTPUT_TOKENS)
    )
    print(f"  init in    : ≈{init_label} tokens · output cap≈{out_label}")
    print(
        f"  TPM ramp   : {'ON ' + f'{tpm_start:,.0f}→{tpm_end:,.0f}' if limit_tpm else 'OFF'}"
    )
    print(
        f"  stop if    : target_tpm={target_tpm or '-'} · "
        f"ttft_sla_ms={ttft_sla_ms or '-'} · max_requests={max_requests or '-'}"
    )
    print(f"  stream%    : {args.stream_pct}")
    print(f"  模式       : {'DRY-RUN' if args.dry_run else ('SMOKE' if args.smoke else 'FULL')}")

    if not args.dry_run and not args.yes and not args.smoke:
        print(
            "\n完整压测：60s 滑窗输入 TPM 爬至 target_tpm 后停止（对齐客户 Peak TPM；MTB 无固定并发；"
            f"默认 target_tpm={DEFAULT_TARGET_TPM:,.0f}，ttft_sla={DEFAULT_TTFT_SLA_MS:.0f}ms）。"
            "确认请加 --yes，或先:\n"
            "  python3 test_kimi_k3_perf_32k.py --smoke\n",
            file=sys.stderr,
        )
        return 2

    if not args.dry_run and not get_api_key():
        print("错误: 请用 --api-key 传入密钥，或设置环境变量 API_KEY", file=sys.stderr)
        return 2

    # 主 pad 覆盖 init p95，会话内按需切片
    master_pad = build_pad(INPUT_MAX, chars_per_token=args.chars_per_token)
    limiter = (
        TpmLimiter(tpm_start, tpm_end, max(ramp_s, 1.0))
        if (limit_tpm and not args.dry_run)
        else None
    )

    stream_n = round(sessions_n * max(0, min(100, args.stream_pct)) / 100)
    plan = [(i, i < stream_n) for i in range(sessions_n)]
    arrivals = session_arrival_times(sessions_n, arrival_start, arrival_end, ramp_s)
    root_rng = random.Random(args.seed)

    run_stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    out_dir = Path(args.out_dir) / supplier_dirname() / f"run-{run_stamp}"
    out_dir.mkdir(parents=True, exist_ok=True)
    print(f"  结果目录   : {out_dir}")
    run_id = uuid.uuid4().hex[:8]
    sessions: list[dict[str, Any]] = []
    t0 = time.perf_counter()
    controller = RunController(
        target_tpm=target_tpm,
        ttft_sla_ms=ttft_sla_ms,
        max_requests=max_requests,
    )
    controller.t0 = t0

    def _job(item: tuple[int, bool], when: float) -> dict[str, Any]:
        idx, use_stream = item
        sess_rng = random.Random(root_rng.randint(1, 2**31 - 1) + idx)
        turns_n = sample_rounds(sess_rng, fixed=turns_fixed)
        init_n = sample_init_tokens(sess_rng, fixed=init_fixed)
        print(
            f"  >> session {idx + 1}/{sessions_n} stream={use_stream} "
            f"turns={turns_n} init≈{init_n} scheduled={when:.2f}s",
            flush=True,
        )
        return run_session(
            idx,
            model=model,
            master_pad=master_pad,
            stream=use_stream,
            dry_run=args.dry_run,
            limiter=limiter,
            turns=turns_n,
            turn_interval=turn_interval_fixed,
            sample_dists=sample_dists,
            init_tokens=init_n,
            chars_per_token=args.chars_per_token,
            rng=sess_rng,
            run_t0=t0,
            scheduled_s=when,
            controller=controller,
        )

    def _launch() -> None:
        workers = inflight_workers(concurrency, sessions_n)
        with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as pool:
            futures: list[concurrent.futures.Future[dict[str, Any]]] = []
            for item, when in zip(plan, arrivals):
                if controller.aborted():
                    break
                if not args.dry_run:
                    delay = when - (time.perf_counter() - t0)
                    if delay > 0:
                        time.sleep(delay)
                if controller.aborted():
                    break
                futures.append(pool.submit(_job, item, when))
            for fut in concurrent.futures.as_completed(futures):
                sessions.append(fut.result())

    _launch()
    sessions.sort(key=lambda s: s.get("session_idx", 0))

    wall_s = time.perf_counter() - t0
    metrics = aggregate(
        sessions,
        wall_s=wall_s,
        ramp_s=ramp_s,
        stop_reason=controller.stop_reason,
        target_tpm=target_tpm,
        sessions_planned=sessions_n,
    )
    report = {
        "run_id": run_id,
        "supplier_name": get_supplier_name(),
        "model": model,
        "base_url": get_base_url(),
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "config": {
            "sessions": sessions_n,
            "turns": turns_fixed,
            "turns_mode": "fixed" if turns_fixed is not None else "sample_dist",
            "turns_dist": DIST_NUM_ROUNDS,
            "concurrency": concurrency,
            "inflight_label": inflight,
            "arrival_rate_start": arrival_start,
            "arrival_rate_end": arrival_end,
            "turn_interval": turn_interval_fixed,
            "turn_interval_mode": (
                "fixed" if turn_interval_fixed is not None else "sample_dist"
            ),
            "turn_interval_dist": DIST_TURN_INTERVAL,
            "limit_tpm": limit_tpm,
            "target_tpm": target_tpm,
            "ttft_sla_ms": ttft_sla_ms,
            "max_requests": max_requests,
            "target_input_tokens": init_fixed,
            "init_prompt_mode": "fixed" if init_fixed is not None else "sample_dist",
            "init_prompt_dist": DIST_INIT_PROMPT,
            "followup_input_dist": DIST_INPUT_FOLLOWUP,
            "output_dist": DIST_OUTPUT,
            "max_output_tokens": MAX_OUTPUT_TOKENS,
            "stream_pct": args.stream_pct,
            "tpm_start": tpm_start,
            "tpm_end": tpm_end,
            "ramp_duration_seconds": ramp_s,
            "chars_per_token": args.chars_per_token,
            "sample_dists": sample_dists,
            "seed": args.seed,
            "profile": "32k multi-turn perf",
            "mode": "dry-run" if args.dry_run else ("smoke" if args.smoke else "full"),
        },
        "metrics": metrics,
        "sessions": [
            {
                "session_idx": s.get("session_idx"),
                "ok": s.get("ok"),
                "result": s.get("result"),
                "stream": s.get("stream"),
                "turns_planned": s.get("turns_planned"),
                "init_tokens": s.get("init_tokens"),
                "scheduled_s": s.get("scheduled_s"),
                "started_s": s.get("started_s"),
                "prompt_tokens_turn1": s.get("prompt_tokens_turn1"),
                "cached_tokens_turn1": s.get("cached_tokens_turn1"),
                "ttft_ms_turn1": s.get("ttft_ms_turn1"),
                "e2e_ms_turn1": s.get("e2e_ms_turn1"),
                "tpot_ms_turn1": s.get("tpot_ms_turn1"),
                "error": s.get("error"),
                "stop_reason": s.get("stop_reason"),
                "turns": [
                    {
                        "turn": t.get("turn"),
                        "ok": t.get("ok"),
                        "status": t.get("status"),
                        "stream": t.get("stream"),
                        "e2e_ms": t.get("e2e_ms"),
                        "ttft_ms": t.get("ttft_ms"),
                        "tpot_ms": t.get("tpot_ms"),
                        "itls_ms": t.get("itls_ms"),
                        "t_start_s": t.get("t_start_s"),
                        "t_end_s": t.get("t_end_s"),
                        "usage": t.get("usage"),
                        "max_tokens": t.get("max_tokens"),
                        "error": t.get("error"),
                    }
                    for t in (s.get("turns") or [])
                ],
            }
            for s in sessions
        ],
    }
    mtb_text = render_mtb_results(report)
    report["mtb_text"] = mtb_text

    json_path = out_dir / "perf-32k-report.json"
    html_path = out_dir / "perf-32k-report.html"
    mtb_path = out_dir / "benchmark-results.txt"
    json_path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    mtb_path.write_text(mtb_text + "\n", encoding="utf-8")
    render_html(report, html_path)

    print("\n" + mtb_text)
    print(f"\n结果目录   : {out_dir}")
    print(f"JSON       : {json_path}")
    print(f"HTML       : {html_path}")
    print(f"MTB 图示   : {mtb_path}")

    return 0 if metrics["scenario_compliant"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
