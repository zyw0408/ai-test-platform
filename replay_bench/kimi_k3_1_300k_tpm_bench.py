#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""kimi-k3.1-pro · 30 万输入 · 1000 万 TPM 阶梯压测（渠道 361 / 431 / 523 / 355）

设计口径（与主模型实测基线对齐，勿擅改）：
  · 每请求输入 300,000 tokens；目标 10,000,000 TPM
    ⇒ 33.33 req/min = 0.5556 req/s，平均间隔 1.80s
  · TPM 口径 = 以「请求完成时刻」为右端点的 60s trailing window 内 input token 总和
    （compute_peak_input_tpm / RunController 复用 Kimi-K3基准测试指导/kimi-k3/test_kimi_k3_perf_32k.py）
  · 思考开启 + max_tokens=10 ⇒ 10 个 completion tokens 全被 reasoning 吃掉，
    finish_reason=length 且 content==""，属预期行为，归类 expected_thinking_truncated（成功）

prompt 构造红线：
  Kimi 分词器对连续空格约 100 字节 ≈ 1 Token，压测绝不能用空格凑量（prefill 计算量失真）。
  必须用词表拼接：1 个词 ≈ 1 token（渠道 391 / 355 实测）。

安全红线：
  · 严禁硬编码 Key；统一 cred() 读环境变量 → Windows 注册表 HKCU\\Environment 兜底
  · 日志/报告只输出脱敏 Key（前 7 位 + 后 4 位）
  · 不走管理面 API（NEWAPI_ADMIN_ACCESS_TOKEN 对 /api/channel/ 返回 401），仅 Key Pin 走推理面

运行模式：
  --dry-run      零费用：虚拟时钟事件循环，复用同一套 TpmSchedule/RunController/统计/报告
  --smoke        低成本真实冒烟（默认 2 个请求），无需 --yes
  全量            阶梯 / 爬坡真实压测，必须 --yes（否则打印预算后退出）

用法：
  python replay_bench/kimi_k3_1_300k_tpm_bench.py --channels 355 --dry-run --yes
  python replay_bench/kimi_k3_1_300k_tpm_bench.py --channels 355 --smoke
  python replay_bench/kimi_k3_1_300k_tpm_bench.py --channels 361,431,523,355 --yes
"""

from __future__ import annotations

import argparse
import hashlib
import html as html_mod
import json
import math
import os
import random
import re
import sys
import threading
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Iterable

try:  # requests 缺失时回退 urllib（不影响口径，仅便利性）
    import requests
except Exception:  # noqa: BLE001
    requests = None  # type: ignore

ROOT = Path(__file__).resolve().parent.parent
REPORTS_DIR = ROOT / "reports"
RESULTS_DIR = ROOT / "reports"

DEFAULT_URL = "https://pinducloud.com.cn/v1/chat/completions"
DEFAULT_MODEL = "kimi-k3.1-pro"
DEFAULT_CHANNELS = "361,431,523,355"

# ---------------------------------------------------------------- 基准常量
TOKENS_PER_REQUEST = 300_000
TARGET_TPM = 10_000_000
TPM_WINDOW_S = 60.0
TPM_MIN_ELAPSED_S = 30.0
TTFT_SLA_MIN_SAMPLES = 50
TTFT_SLA_MIN_ELAPSED_S = 60.0

DEFAULT_RAMP_START_TPM = 300_000
DEFAULT_RAMP_DURATION_S = 300.0
DEFAULT_STEADY_DURATION_S = 180.0
DEFAULT_PLATEAUS = "300000,600000,1200000,3000000,6000000,10000000"
DEFAULT_PLATEAU_HOLD_S = 90.0
DEFAULT_TTFT_SLA_MS = 60_000.0
DEFAULT_READ_TIMEOUT_S = 900.0
DEFAULT_CONNECT_TIMEOUT_S = 60.0
CONCURRENCY_FLOOR = 1
CONCURRENCY_CEIL = 200
CONCURRENCY_SAFETY = 1.3

PREFLIGHT_N = 3
SMOKE_MAX_REQUESTS = 2
# --smoke 的真实请求总数上限（含前置预检），确保冒烟零浪费：preflight_n + max_requests == 总数
SMOKE_TOTAL_REQUESTS = 2
SMOKE_READ_TIMEOUT_S = 900.0

# prompt 词表：Kimi 分词器下 1 词 ≈ 1 token（渠道 391/355 实测）
WORDS = [
    "system", "analysis", "benchmark", "performance", "latency",
    "caching", "protocol", "gateway", "evaluation", "throughput",
]
PROMPT_SUFFIX = "只回复：收到"
# 300k 基线：299,980 词 + 尾缀 ⇒ prompt_tokens 300,086~300,098
WORD_BUDGET_OFFSET = 20
COLD_SALT_WORD_ALLOWANCE = 12

CATEGORY_OK = "expected_thinking_truncated"
CATEGORY_OK_CONTENT = "ok_with_content"
SUCCESS_CATEGORIES = {CATEGORY_OK, CATEGORY_OK_CONTENT}
# 计费/鉴权类致命态：余额打穿（403 pre_consume_token_quota_failed）与
# 余额归零后 Key 被锁（401 Invalid token）。二者都不是渠道容量问题，
# 继续压只会烧时间并污染 TPM 曲线，故与 unavailable 同级处理。
CATEGORY_QUOTA = "quota_exhausted"
CATEGORY_AUTH = "auth_invalid"
HARD_UNAVAILABLE = {"unavailable", "no_upstream", CATEGORY_QUOTA, CATEGORY_AUTH}
# 连续几条致命错误才停（避免单条抖动误杀整轮）
FATAL_STREAK_LIMIT = 3
FATAL_STOP_REASON = {
    CATEGORY_QUOTA: "quota_exhausted",
    CATEGORY_AUTH: "auth_invalid",
}

_IO_LOCK = threading.Lock()


# ============================================================ 凭据（严禁硬编码）
def cred(name: str) -> str:
    """环境变量优先，Windows 注册表 HKCU\\Environment 兜底。"""
    val = (os.getenv(name) or "").strip()
    if val:
        return val
    if sys.platform == "win32":
        try:
            import winreg  # type: ignore

            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Environment") as k:
                reg_val, _ = winreg.QueryValueEx(k, name)
                return (reg_val or "").strip()
        except Exception:  # noqa: BLE001
            pass
    return ""


def base_admin_key() -> str:
    raw = cred("NEWAPI_ADMIN_KEY")
    if not raw:
        raise SystemExit(
            "未检测到 NEWAPI_ADMIN_KEY（环境变量与注册表 HKCU\\Environment 均无）。"
            "请先注入管理员 Key，脚本不会使用任何硬编码凭据。"
        )
    return re.sub(r"-\d+$", "", raw.strip())


def pinned_key(channel_id: int) -> str:
    """NewAPI 管理员 Key 后缀 Pin：直通指定渠道（不走管理面 API）。"""
    return f"{base_admin_key()}-{channel_id}"


def mask_key(key: str) -> str:
    if not key:
        return "(none)"
    if len(key) <= 12:
        return key[:3] + "..." + key[-2:]
    return f"{key[:7]}...{key[-4:]}"


# ============================================================ prompt 构造
def build_prompt(input_tokens: int, salt: str | None = None) -> tuple[str, dict[str, Any]]:
    """词表拼接出 ≈ input_tokens tokens 的 prompt；salt 置于头部用于强制 cache miss。"""
    n_words = max(1, int(input_tokens) - WORD_BUDGET_OFFSET)
    if salt:
        n_words = max(1, n_words - COLD_SALT_WORD_ALLOWANCE)
    body = " ".join((WORDS * (n_words // len(WORDS) + 1))[:n_words])
    if salt:
        text = f"{salt} {body} {PROMPT_SUFFIX}"
    else:
        text = f"{body} {PROMPT_SUFFIX}"
    meta = {
        "words": n_words,
        "chars": len(text),
        "bytes": len(text.encode("utf-8")),
        "salt": salt or "",
        "sha256_12": hashlib.sha256(text.encode("utf-8")).hexdigest()[:12],
    }
    return text, meta


def cold_salt(idx: int, channel_id: int) -> str:
    return f"COLD_{channel_id}_{idx}_{uuid.uuid4().hex[:16]}"


# ============================================================ TPM 调度数学
@dataclass
class Segment:
    """区间 [t0, t1) 的速率形态。shape='const' 恒为 tpm；'linear' 从 tpm 线性到 t1 处的 end_tpm。"""

    t0: float
    t1: float
    tpm: float
    end_tpm: float
    shape: str = "const"

    def rate_at(self, t: float) -> float:
        if self.shape == "const" or self.t1 <= self.t0:
            return self.tpm
        ratio = min(1.0, max(0.0, (t - self.t0) / (self.t1 - self.t0)))
        return self.tpm + (self.end_tpm - self.tpm) * ratio

    def tokens_by(self, dt: float) -> float:
        """区间内经过 dt（≤ 区间长度）累积的 allowance tokens（∫ rate/60 dt）。"""
        if dt <= 0:
            return 0.0
        if self.shape == "const" or self.t1 <= self.t0:
            return self.tpm / 60.0 * dt
        span = self.t1 - self.t0
        dt = min(dt, span)
        r0 = self.tpm
        slope = (self.end_tpm - self.tpm) / span
        return (r0 * dt + 0.5 * slope * dt * dt) / 60.0


class TpmSchedule:
    """分段速率表；allowance_at(t) = ∫₀ᵗ rate/60 du，即「截至 t 时刻累计允许消耗的 token」。"""

    def __init__(self, segments: list[Segment]) -> None:
        self.segments = sorted(segments, key=lambda s: s.t0) or [
            Segment(0.0, 1e18, 1.0, 1.0, "const")
        ]

    @classmethod
    def staircase(cls, levels: list[float], hold_s: float) -> "TpmSchedule":
        segs: list[Segment] = []
        t = 0.0
        for lv in levels:
            segs.append(Segment(t, t + hold_s, float(lv), float(lv), "const"))
            t += hold_s
        # 末档之后保持末档速率（steady 阶段的额度来源）
        segs.append(Segment(t, t + 1e9, float(levels[-1]), float(levels[-1]), "const"))
        return cls(segs)

    @classmethod
    def ramp(
        cls, start_tpm: float, target_tpm: float, ramp_s: float, tail_tpm: float | None = None
    ) -> "TpmSchedule":
        tail = float(tail_tpm if tail_tpm and tail_tpm > 0 else target_tpm)
        segs = [Segment(0.0, max(ramp_s, 1e-3), float(start_tpm), float(target_tpm), "linear")]
        segs.append(Segment(segs[0].t1, segs[0].t1 + 1e9, tail, tail, "const"))
        return cls(segs)

    def _find(self, t: float) -> Segment:
        segs = self.segments
        if t <= segs[0].t0:
            return segs[0]
        for seg in segs:
            if seg.t0 <= t < seg.t1:
                return seg
        return segs[-1]

    def tpm_at(self, t: float) -> float:
        if t <= 0:
            return self.segments[0].tpm
        return self._find(t).rate_at(t)

    def allowance_at(self, t: float) -> float:
        if t <= 0:
            return 0.0
        total = 0.0
        for seg in self.segments:
            if t <= seg.t0:
                break
            span = min(t, seg.t1) - seg.t0
            total += seg.tokens_by(span)
            if t <= seg.t1:
                break
        return total

    def time_to_afford(self, spent: float, need: float, now_t: float) -> float:
        """返回从 now_t 起、需等待多久才能再消耗 need 个 token（已满足则 0）。"""
        base = self.allowance_at(now_t)
        if base - spent >= need:
            return 0.0
        lo, hi = 0.0, 1.0
        for _ in range(200):  # 指数扩张上界
            if self.allowance_at(now_t + hi) - spent >= need:
                break
            hi *= 2.0
            if hi > 1e7:
                return hi
        for _ in range(80):  # 二分
            mid = (lo + hi) / 2.0
            if self.allowance_at(now_t + mid) - spent >= need:
                hi = mid
            else:
                lo = mid
        return hi

    def segment_bounds(self) -> list[tuple[float, float, float]]:
        """[(t0, t1, tpm)]，用于阶梯阶段推进（跳过哨兵末段）。"""
        out = []
        for seg in self.segments:
            if seg.t1 - seg.t0 > 1e8:
                break
            out.append((seg.t0, seg.t1, seg.tpm))
        return out


class TpmLimiter:
    """TPM 令牌桶（阻塞式匀速消耗）。

    acquire() 语义对齐 test_kimi_k3_perf_32k.TpmLimiter：按「累计允许额度」判定，
    额度不足时小步 sleep 重试；peak_tpm 记录瞬时速率峰值。
    差异（必要且已记录）：额度改为对分段速率的积分 allowance_at()，否则阶梯跳档
    会因 allowed = tpm*elapsed 的历史累积口径而瞬间放出巨大突发。
    """

    def __init__(self, schedule: TpmSchedule, clock: Callable[[], float] | None = None) -> None:
        self.schedule = schedule
        self._clock = clock or (lambda: time.perf_counter())
        self.t0 = self._clock()
        self.tokens_spent = 0.0
        self.peak_tpm = 0.0
        self._lock = threading.Lock()

    def elapsed(self) -> float:
        return max(self._clock() - self.t0, 1e-6)

    def current_tpm(self) -> float:
        return self.schedule.tpm_at(self.elapsed())

    def allowed(self) -> float:
        return self.schedule.allowance_at(self.elapsed())

    def adjust(self, delta_tokens: float) -> None:
        """响应回传真实 prompt_tokens 后校正占额差额（正数=实际比预估多）。"""
        with self._lock:
            self.tokens_spent += float(delta_tokens)

    def acquire(self, tokens: float) -> None:
        tokens = max(tokens, 1.0)
        while True:
            with self._lock:
                elapsed = self.elapsed()
                allowed = self.schedule.allowance_at(elapsed)
                if self.tokens_spent + tokens <= allowed + 1.0:
                    self.tokens_spent += tokens
                    inst_tpm = self.tokens_spent / (elapsed / 60.0)
                    if inst_tpm > self.peak_tpm:
                        self.peak_tpm = inst_tpm
                    return
                deficit = self.tokens_spent + tokens - allowed
                tpm = max(self.schedule.tpm_at(elapsed), 1.0)
                sleep_s = min(2.0, max(0.01, deficit / tpm * 60.0))
            time.sleep(sleep_s)

    def try_reserve(self, tokens: float, now_t: float) -> tuple[bool, float]:
        """非阻塞占额：成功返回 (True, 0)，失败返回 (False, 还需等待秒数)。"""
        with self._lock:
            allowed = self.schedule.allowance_at(now_t)
            if self.tokens_spent + tokens <= allowed + 1.0:
                self.tokens_spent += tokens
                inst = self.tokens_spent / (max(now_t, 1e-6) / 60.0)
                if inst > self.peak_tpm:
                    self.peak_tpm = inst
                return True, 0.0
            wait = self.schedule.time_to_afford(self.tokens_spent, tokens, now_t)
            return False, max(wait, 0.01)


def compute_peak_input_tpm(
    events: list[tuple[float, int]], *, window_s: float = 60.0
) -> float:
    """任意 60s 窗口内的最大输入 TPM（窗口 token 数；60s 窗下即 tok/min）。

    与停测、报告同一口径：以请求完成时刻为右端点的滑窗。
    与 test_kimi_k3_perf_32k.compute_peak_input_tpm 完全一致。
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


def percentile(values: list[float], p: float) -> float | None:
    if not values:
        return None
    xs = sorted(float(v) for v in values)
    if len(xs) == 1:
        return float(xs[0])
    k = (len(xs) - 1) * (p / 100.0)
    f = int(k)
    c = min(f + 1, len(xs) - 1)
    if f == c:
        return float(xs[f])
    return float(xs[f] + (xs[c] - xs[f]) * (k - f))


def pct_block(values: Iterable[float | None]) -> dict[str, float | None]:
    nums = [float(v) for v in values if v is not None]
    if not nums:
        return {"n": 0, "avg": None, "p50": None, "p90": None, "p99": None}
    return {
        "n": len(nums),
        "avg": round(sum(nums) / len(nums), 2),
        "p50": round(percentile(nums, 50) or 0.0, 2),
        "p90": round(percentile(nums, 90) or 0.0, 2),
        "p99": round(percentile(nums, 99) or 0.0, 2),
    }


class RunController:
    """停测判据（对齐 MTB / test_kimi_k3_perf_32k.RunController 语义）。

    stop_reason: target_tpm_reached / ttft_sla_exceeded / max_requests_reached /
                 all_sessions_completed / channel_unavailable / plateau_sla_degraded /
                 duration_elapsed / aborted
    """

    def __init__(
        self,
        *,
        target_tpm: float | None = None,
        ttft_sla_ms: float | None = None,
        max_requests: int | None = None,
        tpm_window_s: float = TPM_WINDOW_S,
        tpm_min_elapsed_s: float = TPM_MIN_ELAPSED_S,
        ttft_min_samples: int = TTFT_SLA_MIN_SAMPLES,
        ttft_min_elapsed_s: float = TTFT_SLA_MIN_ELAPSED_S,
        hard_deadline_s: float | None = None,
    ) -> None:
        self.target_tpm = float(target_tpm) if target_tpm and target_tpm > 0 else None
        self.ttft_sla_ms = float(ttft_sla_ms) if ttft_sla_ms and ttft_sla_ms > 0 else None
        self.max_requests = int(max_requests) if max_requests and max_requests > 0 else None
        self.tpm_window_s = max(float(tpm_window_s), 1.0)
        self.tpm_min_elapsed_s = max(float(tpm_min_elapsed_s), 1.0)
        self.ttft_min_samples = max(int(ttft_min_samples), 1)
        self.ttft_min_elapsed_s = max(float(ttft_min_elapsed_s), 1.0)
        self.hard_deadline_s = hard_deadline_s
        self.stop_reason = "all_sessions_completed"
        self._abort = threading.Event()
        self._lock = threading.Lock()
        self._streak_lock = threading.Lock()
        self.fatal_streak = 0
        self.prompt_tokens = 0
        self.request_count = 0
        self.ttfts: list[float] = []
        self._window: list[tuple[float, int]] = []
        self._window_tokens = 0
        self.peak_tpm = 0.0
        self.t0 = time.perf_counter()

    # -- 生命周期
    def aborted(self) -> bool:
        return self._abort.is_set()

    def abort(self, reason: str) -> None:
        with self._lock:
            if not self._abort.is_set():
                self.stop_reason = reason
                self._abort.set()

    def elapsed(self) -> float:
        return max(time.perf_counter() - self.t0, 1e-6)

    # -- 记账
    def record(
        self,
        *,
        prompt_tokens: int = 0,
        ttft_ms: float | None = None,
        request_completed: bool = False,
        now_t: float | None = None,
    ) -> None:
        with self._lock:
            if request_completed:
                self.request_count += 1
                if (
                    not self._abort.is_set()
                    and self.max_requests is not None
                    and self.request_count >= self.max_requests
                ):
                    self.stop_reason = "max_requests_reached"
                    self._abort.set()
            ptok = max(0, int(prompt_tokens or 0))
            elapsed = now_t if now_t is not None else self.elapsed()
            elapsed = max(elapsed, 1e-6)
            if self.hard_deadline_s and elapsed >= self.hard_deadline_s and not self._abort.is_set():
                self.stop_reason = "duration_elapsed"
                self._abort.set()
            if ptok:
                self.prompt_tokens += ptok
                self._window.append((elapsed, ptok))
                self._window_tokens += ptok
                cutoff = elapsed - self.tpm_window_s
                while self._window and self._window[0][0] < cutoff:
                    _, tok = self._window.pop(0)
                    self._window_tokens -= tok
                window_tpm = self._window_tokens / (self.tpm_window_s / 60.0)
                if window_tpm > self.peak_tpm:
                    self.peak_tpm = window_tpm
            if ttft_ms is not None:
                self.ttfts.append(float(ttft_ms))
            if self._abort.is_set():
                return
            if (
                self.target_tpm is not None
                and elapsed >= self.tpm_min_elapsed_s
                and self.peak_tpm >= self.target_tpm
            ):
                self.stop_reason = "target_tpm_reached"
                self._abort.set()
                return
            if (
                self.ttft_sla_ms is not None
                and elapsed >= self.ttft_min_elapsed_s
                and len(self.ttfts) >= self.ttft_min_samples
            ):
                p50 = percentile(self.ttfts, 50)
                if p50 is not None and float(p50) > self.ttft_sla_ms:
                    self.stop_reason = "ttft_sla_exceeded"
                    self._abort.set()

    def window_peak(self) -> float:
        with self._lock:
            return self.peak_tpm

    def events(self) -> list[tuple[float, int]]:
        with self._lock:
            return list(self._window)


# ============================================================ 分类
def classify(
    *,
    status: int | None,
    finish_reason: str | None,
    content: str,
    reasoning_tokens: int,
    error_code: str | None,
    error_message: str,
    sse_broken: bool,
    usage_present: bool,
    is_timeout: bool,
) -> str:
    if is_timeout:
        return "timeout"
    if status == 401:
        # 余额归零后 Key 被网关注销/停用，全量 401 Invalid token
        return CATEGORY_AUTH
    if status == 403:
        low = f"{error_code or ''} {error_message or ''}".lower()
        if "quota" in low or "额度" in (error_message or "") or "余额" in (error_message or ""):
            # token quota is not enough / pre_consume_token_quota_failed
            return CATEGORY_QUOTA
    if status == 429:
        return "rate_limited"
    if status in (400, 403, 404):
        low = f"{error_code or ''} {error_message or ''}".lower()
        if status == 400 and ("invalid channel" in low or "channel id" in low):
            return "unavailable"
        if "disabled" in low or "no available" in low and "channel" in low:
            return "unavailable"
        if status in (400, 403) and ("channel" in low):
            return "unavailable"
        return "protocol_error"
    if status == 503 or (error_code or "").lower() in ("model_not_found",):
        low = f"{error_code or ''} {error_message or ''}".lower()
        if "no available" in low or "无可用渠道" in (error_message or "") or "model_not_found" in low:
            return "no_upstream"
        return "protocol_error"
    if status is None:
        return "protocol_error"
    if not (200 <= status < 300):
        return "protocol_error"
    if sse_broken:
        return "protocol_error"
    if not usage_present:
        return "protocol_error"
    if content:
        return CATEGORY_OK_CONTENT
    # HTTP 200 + 空 content：max_tokens=10 全被 reasoning 吃掉，finish_reason=length 属预期
    if finish_reason == "length" and reasoning_tokens > 0:
        return CATEGORY_OK
    if finish_reason == "length" and reasoning_tokens == 0:
        return "protocol_error"
    return CATEGORY_OK if finish_reason in (None, "stop") else CATEGORY_OK


# ============================================================ 单请求
@dataclass
class ReqResult:
    idx: int
    channel: int
    launched_at: float = 0.0
    completed_at: float = 0.0
    plateau_tpm: float = 0.0
    mode: str = ""
    status: int | None = None
    ttft_ms: float | None = None
    total_ms: float | None = None
    prompt_tokens: int = 0
    cached_tokens: int = 0
    cache_write_tokens: int = 0
    completion_tokens: int = 0
    reasoning_tokens: int = 0
    finish_reason: str | None = None
    content_len: int = 0
    reasoning_text_len: int = 0
    chunk_count: int = 0
    error_code: str | None = None
    error_message: str = ""
    request_id: str = ""
    category: str = ""
    prompt_chars: int = 0
    prompt_sha12: str = ""
    stream: bool = True
    usage: dict[str, Any] = field(default_factory=dict)
    raw_snippet: str = ""
    sample_chunks: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        d = self.__dict__.copy()
        for k in ("ttft_ms", "total_ms"):
            if d.get(k) is not None:
                d[k] = round(float(d[k]), 2)
        for k in ("launched_at", "completed_at"):
            d[k] = round(float(d[k]), 3)
        return d


_RID_HEADERS = (
    "x-oneapi-request-id", "x-request-id", "x-new-api-request-id",
    "request-id", "x-requestid", "traceparent", "x-trace-id",
)
_RID_BODY_RE = re.compile(r"request\s*id:\s*([A-Za-z0-9_\-]+)", re.I)


def _as_int(v: Any) -> int:
    try:
        return int(v)
    except (TypeError, ValueError):
        return 0


def _extract_usage(usage: dict[str, Any] | None) -> dict[str, Any]:
    """归一化 usage：prompt / completion / cached / cache_write / reasoning。"""
    usage = usage if isinstance(usage, dict) else {}
    details = usage.get("prompt_tokens_details") or {}
    if not isinstance(details, dict):
        details = {}
    comp_details = usage.get("completion_tokens_details") or {}
    if not isinstance(comp_details, dict):
        comp_details = {}
    cache_creation = usage.get("cache_creation") or {}
    if not isinstance(cache_creation, dict):
        cache_creation = {}

    cached = 0
    for v in (
        usage.get("cached_tokens"),
        usage.get("cache_read_input_tokens"),
        usage.get("prompt_cache_hit_tokens"),
        details.get("cached_tokens"),
        details.get("cache_read_tokens"),
        details.get("cache_read_input_tokens"),
    ):
        n = _as_int(v)
        if n:
            cached = n
            break

    cache_write = 0
    for v in (
        usage.get("cache_creation_input_tokens"),
        usage.get("prompt_cache_miss_tokens"),
        details.get("cache_creation_tokens"),
        details.get("cache_creation_input_tokens"),
        cache_creation.get("ephemeral_5m_input_tokens"),
        cache_creation.get("ephemeral_1h_input_tokens"),
    ):
        n = _as_int(v)
        if n:
            cache_write += n

    reasoning = 0
    for v in (
        usage.get("reasoning_tokens"),
        usage.get("completion_thinking_tokens"),
        usage.get("thinking_tokens"),
        comp_details.get("reasoning_tokens"),
    ):
        n = _as_int(v)
        if n:
            reasoning = n
            break

    return {
        "prompt_tokens": _as_int(usage.get("prompt_tokens")),
        "completion_tokens": _as_int(usage.get("completion_tokens")),
        "cached_tokens": cached,
        "cache_write_tokens": cache_write,
        "reasoning_tokens": reasoning,
        "raw": usage,
    }


def send_request(
    *,
    url: str,
    key: str,
    model: str,
    prompt: str,
    max_tokens: int,
    stream: bool,
    thinking: str,
    read_timeout: float,
    connect_timeout: float,
    res: ReqResult,
) -> ReqResult:
    """流式/非流式单请求；采集 TTFT、usage、finish_reason、request id、原始报文片段。"""
    payload: dict[str, Any] = {
        "model": model,
        "messages": [{"role": "user", "content": prompt}],
        "max_tokens": max_tokens,
        "stream": stream,
    }
    if stream:
        payload["stream_options"] = {"include_usage": True}
    if thinking == "off":
        payload["thinking"] = {"type": "disabled"}

    headers = {
        "Content-Type": "application/json",
        "Authorization": f"Bearer {key}",
    }
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    t0 = time.perf_counter()
    res.prompt_chars = len(prompt)

    if requests is None:  # pragma: no cover - 环境兜底
        raise RuntimeError("requests 不可用，无法执行真实请求")

    try:
        resp = requests.post(
            url,
            data=body,
            headers=headers,
            stream=stream,
            timeout=(connect_timeout, read_timeout),
        )
    except Exception as exc:  # noqa: BLE001
        res.total_ms = (time.perf_counter() - t0) * 1000.0
        name = type(exc).__name__
        res.error_message = f"{name}: {exc}"
        res.category = "timeout" if "Timeout" in name or "timed out" in str(exc) else "protocol_error"
        res.status = None
        return res

    res.status = resp.status_code
    res.request_id = next(
        (resp.headers.get(h) for h in _RID_HEADERS if resp.headers.get(h)), ""
    ) or ""

    if not (200 <= resp.status_code < 300):
        raw = ""
        try:
            raw = resp.text[:2000]
        except Exception:  # noqa: BLE001
            pass
        res.total_ms = (time.perf_counter() - t0) * 1000.0
        res.raw_snippet = raw
        try:
            err = json.loads(raw)
            e = err.get("error") or {}
            res.error_code = str(e.get("code") or err.get("code") or "") or None
            res.error_message = str(e.get("message") or err.get("message") or raw[:300])
        except Exception:  # noqa: BLE001
            res.error_message = raw[:300]
        m = _RID_BODY_RE.search(raw)
        if m and not res.request_id:
            res.request_id = m.group(1)
        res.category = classify(
            status=res.status,
            finish_reason=None,
            content="",
            reasoning_tokens=0,
            error_code=res.error_code,
            error_message=res.error_message,
            sse_broken=False,
            usage_present=False,
            is_timeout=False,
        )
        resp.close()
        return res

    # ---- 200：流式解析
    if not stream:
        try:
            data = resp.json()
        except Exception as exc:  # noqa: BLE001
            res.total_ms = (time.perf_counter() - t0) * 1000.0
            res.error_message = f"invalid json: {exc}"
            res.category = "protocol_error"
            return res
        res.total_ms = (time.perf_counter() - t0) * 1000.0
        res.ttft_ms = res.total_ms  # 非流式无真实 TTFT，仅作参考
        u = _extract_usage(data.get("usage") if isinstance(data, dict) else None)
        res.usage = u["raw"]
        res.prompt_tokens = u["prompt_tokens"]
        res.completion_tokens = u["completion_tokens"]
        res.cached_tokens = u["cached_tokens"]
        res.cache_write_tokens = u["cache_write_tokens"]
        res.reasoning_tokens = u["reasoning_tokens"]
        choice = ((data.get("choices") or [{}])[0]) if isinstance(data, dict) else {}
        msg = choice.get("message") or {}
        content = msg.get("content") or ""
        reasoning = msg.get("reasoning_content") or ""
        res.finish_reason = choice.get("finish_reason")
        res.content_len = len(content) if isinstance(content, str) else 0
        res.reasoning_text_len = len(reasoning) if isinstance(reasoning, str) else 0
        res.request_id = res.request_id or str((data or {}).get("id") or "")
        res.category = classify(
            status=res.status,
            finish_reason=res.finish_reason,
            content=content if isinstance(content, str) else "",
            reasoning_tokens=res.reasoning_tokens,
            error_code=None,
            error_message="",
            sse_broken=False,
            usage_present=bool(res.prompt_tokens),
            is_timeout=False,
        )
        res.raw_snippet = json.dumps(
            {k: (data or {}).get(k) for k in ("id", "model", "usage")},
            ensure_ascii=False,
        )[:1500]
        return res

    usage_acc: dict[str, Any] = {}
    content_parts: list[str] = []
    reasoning_parts: list[str] = []
    sse_broken = False
    ttft_ms: float | None = None
    chunk_count = 0
    seen_done = False
    samples: list[str] = []

    try:
        for raw_line in resp.iter_lines(decode_unicode=False):
            if res_aborted(res):
                break
            if not raw_line:
                continue
            try:
                line = raw_line.decode("utf-8", errors="replace").strip()
            except Exception:  # noqa: BLE001
                sse_broken = True
                continue
            if line.startswith("data:"):
                line = line[5:].strip()
            if not line or line == "[DONE]":
                if line == "[DONE]":
                    seen_done = True
                continue
            try:
                obj = json.loads(line)
            except json.JSONDecodeError:
                sse_broken = True
                if len(samples) < 3:
                    samples.append(f"[UNPARSABLE] {line[:300]}")
                continue
            if not isinstance(obj, dict):
                sse_broken = True
                continue
            if obj.get("error"):
                err = obj["error"] if isinstance(obj["error"], dict) else {"message": str(obj["error"])}
                res.error_code = str(err.get("code") or "") or None
                res.error_message = str(err.get("message") or "")[:300]
                m = _RID_BODY_RE.search(json.dumps(obj, ensure_ascii=False))
                if m and not res.request_id:
                    res.request_id = m.group(1)
                sse_broken = True
                if len(samples) < 3:
                    samples.append(f"[STREAM-ERROR] {line[:300]}")
                continue
            if obj.get("usage"):
                usage_acc = obj["usage"] if isinstance(obj["usage"], dict) else usage_acc
            rid = obj.get("id")
            if rid and not res.request_id:
                res.request_id = str(rid)
            choices = obj.get("choices") or []
            if not choices:
                continue
            chunk_count += 1
            delta = choices[0].get("delta") or {}
            piece = delta.get("content") or ""
            think = delta.get("reasoning_content") or delta.get("reasoning") or ""
            if piece or think:
                if ttft_ms is None:
                    ttft_ms = (time.perf_counter() - t0) * 1000.0
                if piece:
                    content_parts.append(piece)
                if think:
                    reasoning_parts.append(think)
            if choices[0].get("finish_reason"):
                res.finish_reason = choices[0]["finish_reason"]
            if len(samples) < 6 and chunk_count <= 4:
                samples.append(line[:260])
    except Exception as exc:  # noqa: BLE001
        name = type(exc).__name__
        res.error_message = f"{name}: {exc}"
        if "Timeout" in name or "timed out" in str(exc):
            res.total_ms = (time.perf_counter() - t0) * 1000.0
            res.category = "timeout"
            resp.close()
            return res
        sse_broken = True
    finally:
        try:
            resp.close()
        except Exception:  # noqa: BLE001
            pass

    res.total_ms = (time.perf_counter() - t0) * 1000.0
    res.ttft_ms = ttft_ms
    u = _extract_usage(usage_acc)
    res.usage = u["raw"]
    res.prompt_tokens = u["prompt_tokens"]
    res.completion_tokens = u["completion_tokens"]
    res.cached_tokens = u["cached_tokens"]
    res.cache_write_tokens = u["cache_write_tokens"]
    res.reasoning_tokens = u["reasoning_tokens"]
    res.content_len = len("".join(content_parts))
    res.reasoning_text_len = len("".join(reasoning_parts))
    res.chunk_count = chunk_count
    res.sample_chunks = samples
    if not res.request_id and res.status and res.error_message:
        m = _RID_BODY_RE.search(res.error_message)
        if m:
            res.request_id = m.group(1)
    res.category = classify(
        status=res.status,
        finish_reason=res.finish_reason,
        content="".join(content_parts),
        reasoning_tokens=res.reasoning_tokens,
        error_code=res.error_code,
        error_message=res.error_message,
        sse_broken=sse_broken,
        usage_present=bool(res.prompt_tokens),
        is_timeout=False,
    )
    res.raw_snippet = json.dumps(
        {
            "status": res.status,
            "done": seen_done,
            "chunks": chunk_count,
            "usage": usage_acc,
            "finish_reason": res.finish_reason,
        },
        ensure_ascii=False,
    )[:1500]
    return res


def res_aborted(_res: ReqResult) -> bool:
    return False


# ============================================================ 渠道压测
@dataclass
class PlateauStat:
    index: int
    target_tpm: float
    hold_s: float
    launched: int = 0
    completed: int = 0
    success: int = 0
    peak_tpm: float = 0.0
    ttft_p50_ms: float | None = None
    ttft_p90_ms: float | None = None
    success_rate: float | None = None
    cached_ratio: float | None = None
    degraded: bool = False
    degraded_reason: str = ""
    window_s: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        return self.__dict__.copy()


@dataclass
class ChannelRun:
    channel: int
    available: bool = True
    skip_reason: str = ""
    preflight: list[dict[str, Any]] = field(default_factory=list)
    preflight_p50_ms: float | None = None
    concurrency: int = 0
    concurrency_auto: int = 0
    concurrency_source: str = ""
    cache_mode: str = "cold"
    warmup_cached_ratio: float | None = None
    mode: str = ""
    stop_reason: str = ""
    duration_s: float = 0.0
    requests: list[ReqResult] = field(default_factory=list)
    plateaus: list[PlateauStat] = field(default_factory=list)
    lock: threading.Lock = field(default_factory=threading.Lock, repr=False, compare=False)
    total_input_tokens: int = 0
    total_requests: int = 0
    success_count: int = 0
    category_counts: dict[str, int] = field(default_factory=dict)
    peak_tpm: float = 0.0
    ttft: dict[str, Any] = field(default_factory=dict)
    total_ms: dict[str, Any] = field(default_factory=dict)
    avg_cached_ratio: float | None = None
    avg_cache_write_ratio: float | None = None
    key_masked: str = ""
    notes: list[str] = field(default_factory=list)

    def summary(self) -> dict[str, Any]:
        return {
            "channel": self.channel,
            "available": self.available,
            "skip_reason": self.skip_reason,
            "preflight_p50_ms": self.preflight_p50_ms,
            "concurrency": self.concurrency,
            "concurrency_auto": self.concurrency_auto,
            "concurrency_source": self.concurrency_source,
            "cache_mode": self.cache_mode,
            "warmup_cached_ratio": self.warmup_cached_ratio,
            "mode": self.mode,
            "stop_reason": self.stop_reason,
            "duration_s": round(self.duration_s, 3),
            "total_requests": self.total_requests,
            "success_count": self.success_count,
            "success_rate": round(self.success_count / self.total_requests, 4)
            if self.total_requests
            else None,
            "total_input_tokens": self.total_input_tokens,
            "peak_tpm": round(self.peak_tpm, 2),
            "ttft": self.ttft,
            "total_ms": self.total_ms,
            "avg_cached_ratio": self.avg_cached_ratio,
            "avg_cache_write_ratio": self.avg_cache_write_ratio,
            "category_counts": self.category_counts,
            "key_masked": self.key_masked,
            "notes": self.notes,
            "plateaus": [p.to_dict() for p in self.plateaus],
            "preflight": self.preflight,
        }


def _record(
    run: ChannelRun, res: ReqResult, controller: RunController, lock: threading.Lock
) -> None:
    with lock:
        run.requests.append(res)
    controller.record(
        prompt_tokens=res.prompt_tokens,
        ttft_ms=res.ttft_ms if res.category in SUCCESS_CATEGORIES else None,
        request_completed=True,
    )
    if res.category in HARD_UNAVAILABLE:
        with controller._streak_lock:
            controller.fatal_streak += 1
            streak = controller.fatal_streak
        # 连续 N 条致命错误即停：余额打穿/Key 被锁后继续发请求只会烧时间、拉低成功率
        if streak >= FATAL_STREAK_LIMIT:
            controller.abort(FATAL_STOP_REASON.get(res.category, "channel_unavailable"))
    else:
        with controller._streak_lock:
            controller.fatal_streak = 0


def preflight_channel(
    *,
    channel: int,
    url: str,
    model: str,
    input_tokens: int,
    max_tokens: int,
    thinking: str,
    cache_mode: str,
    n: int,
    timeout_read: float,
    timeout_connect: float,
    dry: bool,
    dry_latency_ms: float = 30_210.0,
) -> tuple[list[dict[str, Any]], float | None, str]:
    """前置 smoke：n 个冷请求，用于可用性判定 + 并发自动推导的 P50。"""
    key = pinned_key(channel)
    out: list[dict[str, Any]] = []
    latencies: list[float] = []
    hard_fail = 0
    skip_reason = ""
    for i in range(n):
        res = ReqResult(idx=i, channel=channel, mode="preflight")
        if dry:
            _stub_result(res, latency_ms=dry_latency_ms, input_tokens=input_tokens, max_tokens=max_tokens)
        else:
            salt = cold_salt(i, channel) if cache_mode == "cold" else None
            prompt, meta = build_prompt(input_tokens, salt)
            res.prompt_sha12 = meta["sha256_12"]
            res = send_request(
                url=url,
                key=key,
                model=model,
                prompt=prompt,
                max_tokens=max_tokens,
                stream=True,
                thinking=thinking,
                read_timeout=max(timeout_read, 600.0),
                connect_timeout=timeout_connect,
                res=res,
            )
        out.append(
            {
                "idx": i,
                "category": res.category,
                "status": res.status,
                "ttft_ms": res.ttft_ms,
                "total_ms": res.total_ms,
                "prompt_tokens": res.prompt_tokens,
                "cached_tokens": res.cached_tokens,
                "finish_reason": res.finish_reason,
                "request_id": res.request_id,
                "error_code": res.error_code,
                "error_message": (res.error_message or "")[:200],
            }
        )
        if res.category in HARD_UNAVAILABLE:
            hard_fail += 1
            skip_reason = f"{res.category}: HTTP {res.status} · {(res.error_message or '')[:160]}"
            if hard_fail >= 2 or i == 0:
                break
        else:
            hard_fail = 0
        if res.total_ms:
            latencies.append(float(res.total_ms))
        if not dry:
            time.sleep(0.4)
    p50 = percentile(latencies, 50) if latencies else None
    return out, p50, skip_reason


def _stub_result(
    res: ReqResult,
    *,
    latency_ms: float,
    input_tokens: int,
    max_tokens: int,
    rng: random.Random | None = None,
    warm: bool = False,
) -> ReqResult:
    """dry-run 合成响应：形态严格对齐 355 实测（355 冷启动 TTFT 30.21s / 热 8.45s）。"""
    rng = rng or random.Random(0xC0FFEE)
    jitter = rng.uniform(0.92, 1.12)
    lat = latency_ms * jitter
    res.status = 200
    res.ttft_ms = lat
    res.total_ms = lat + rng.uniform(20, 90)
    res.prompt_tokens = input_tokens + rng.randint(86, 98)
    res.cached_tokens = res.prompt_tokens if warm else 0
    res.cache_write_tokens = 0 if warm else res.prompt_tokens
    res.completion_tokens = max_tokens
    res.reasoning_tokens = max_tokens
    res.finish_reason = "length"
    res.content_len = 0
    res.reasoning_text_len = 42
    res.chunk_count = 8
    res.request_id = f"dry{uuid.uuid4().hex[:20]}"
    res.category = CATEGORY_OK
    res.usage = {
        "prompt_tokens": res.prompt_tokens,
        "completion_tokens": res.completion_tokens,
        "total_tokens": res.prompt_tokens + res.completion_tokens,
        "completion_tokens_details": {"reasoning_tokens": res.reasoning_tokens},
        "cached_tokens": res.cached_tokens,
    }
    res.sample_chunks = ['data: {"dry_run": true}']
    res.raw_snippet = json.dumps({"dry_run": True, "usage": res.usage}, ensure_ascii=False)
    return res


def bench_channel(
    *,
    channel: int,
    args: argparse.Namespace,
    schedule: TpmSchedule,
    controller_factory: Callable[[float | None], RunController],
    dry: bool,
) -> ChannelRun:
    run = ChannelRun(channel=channel, mode=args.mode, cache_mode=args.cache_mode)
    key = pinned_key(channel)
    run.key_masked = mask_key(key)

    # ---- 前置 smoke / 可用性判定
    preflight, p50, skip_reason = preflight_channel(
        channel=channel,
        url=args.url,
        model=args.model,
        input_tokens=args.input_tokens,
        max_tokens=args.max_tokens,
        thinking=args.thinking,
        cache_mode=args.cache_mode,
        n=args.preflight_n,
        timeout_read=args.read_timeout_s,
        timeout_connect=args.connect_timeout_s,
        dry=dry,
        dry_latency_ms=args.dry_latency_ms,
    )
    run.preflight = preflight
    run.preflight_p50_ms = round(p50, 2) if p50 else None
    if skip_reason:
        run.available = False
        run.skip_reason = skip_reason
        run.stop_reason = "channel_unavailable"
        run.notes.append(f"前置预检未通过，跳过压测：{skip_reason}")
        return run

    # ---- 并发推导
    rpm = args.target_tpm / max(args.input_tokens, 1)
    rps = rpm / 60.0
    measured = (p50 or 30_000.0) / 1000.0
    auto = max(
        CONCURRENCY_FLOOR,
        min(CONCURRENCY_CEIL, int(math.ceil(rps * measured * CONCURRENCY_SAFETY))),
    )
    run.concurrency_auto = auto
    if args.concurrency and args.concurrency > 0:
        run.concurrency = int(args.concurrency)
        run.concurrency_source = "用户显式（偏离自动推导）"
        if run.concurrency != auto:
            run.notes.append(
                f"--concurrency {run.concurrency} 覆盖自动推导值 {auto}"
                f"（{rps:.4f} rps × {measured:.2f}s × {CONCURRENCY_SAFETY}）"
            )
    else:
        run.concurrency = auto
        run.concurrency_source = "自动推导 ceil(rps × P50 × 1.3)"
    run.notes.append(
        f"需求速率 {rps:.4f} req/s（{rpm:.2f} req/min），实测 P50 {measured:.2f}s ⇒ 并发 {run.concurrency}"
    )

    # ---- warm 模式预热校验
    if args.cache_mode == "warm":
        w = ReqResult(idx=-1, channel=channel, mode="warmup")
        if dry:
            _stub_result(
                w, latency_ms=args.dry_warm_latency_ms,
                input_tokens=args.input_tokens, max_tokens=args.max_tokens, warm=True,
            )
        else:
            prompt, meta = build_prompt(args.input_tokens, None)
            w.prompt_sha12 = meta["sha256_12"]
            w = send_request(
                url=args.url, key=key, model=args.model, prompt=prompt,
                max_tokens=args.max_tokens, stream=True, thinking=args.thinking,
                read_timeout=args.read_timeout_s, connect_timeout=args.connect_timeout_s, res=w,
            )
        ratio = (w.cached_tokens / w.prompt_tokens) if w.prompt_tokens else 0.0
        run.warmup_cached_ratio = round(ratio, 6)
        if ratio < 0.95:
            run.available = False
            run.skip_reason = (
                f"warm 预热未确认缓存命中：cached_tokens={w.cached_tokens} / "
                f"prompt_tokens={w.prompt_tokens} = {ratio:.4f} < 0.95"
            )
            run.stop_reason = "warm_cache_not_confirmed"
            run.notes.append(run.skip_reason)
            return run

    # ---- 正式压测
    if dry:
        _run_dry_loop(run=run, args=args, schedule=schedule, controller_factory=controller_factory)
    else:
        _run_threaded(
            run=run, args=args, schedule=schedule,
            controller_factory=controller_factory, key=key,
        )

    _finalize(run)
    return run


def _run_threaded(
    *,
    run: ChannelRun,
    args: argparse.Namespace,
    schedule: TpmSchedule,
    controller_factory: Callable[[float | None], RunController],
    key: str,
) -> None:
    total_budget_s = None
    if args.mode == "staircase":
        total_budget_s = sum(args.levels) * 0 + args.plateau_hold_s * len(args.levels)
        total_budget_s += args.steady_duration_s
    else:
        total_budget_s = args.ramp_duration_s + args.steady_duration_s
    controller = controller_factory(total_budget_s)
    limiter = TpmLimiter(schedule)
    controller.t0 = limiter.t0

    est_tokens = float(args.input_tokens)
    actual_sum = 0
    actual_n = 0
    records_lock = threading.Lock()
    idx_lock = threading.Lock()
    idx_counter = {"n": 0}
    stop_flag = threading.Event()

    # 阶梯阶段推进线程
    def phase_clock() -> None:
        bounds = schedule.segment_bounds()
        prev = None
        while not stop_flag.is_set() and not controller.aborted():
            elapsed = limiter.elapsed()
            cur_idx = 0
            for i, (t0, t1, _) in enumerate(bounds):
                if t0 <= elapsed < t1:
                    cur_idx = i
                    break
            else:
                cur_idx = len(bounds) - 1
            if run.plateaus and cur_idx != prev:
                if prev is not None:
                    snap = run.plateaus[prev]
                    snap.window_s = elapsed - bounds[prev][0]
                    _snapshot_plateau(run, snap, since=bounds[prev][0], until=elapsed)
                    if snap.degraded and args.stop_on_sla:
                        controller.abort("plateau_sla_degraded")
                        break
                prev = cur_idx
            time.sleep(0.25)
        if prev is not None and run.plateaus:
            snap = run.plateaus[prev]
            _snapshot_plateau(run, snap, since=bounds[prev][0], until=limiter.elapsed())

    bounds = schedule.segment_bounds()
    last = len(bounds) - 1
    for i, (t0, t1, tpm) in enumerate(bounds):
        # 末档（= target TPM 档）额外承担 steady 保持时长，故 hold 记为 t1-t0 + steady
        hold = (t1 - t0) if i < last else (t1 - t0) + args.steady_duration_s
        run.plateaus.append(PlateauStat(index=i, target_tpm=tpm, hold_s=hold))

    def worker(wid: int) -> None:
        nonlocal actual_sum, actual_n
        while not stop_flag.is_set() and not controller.aborted():
            with idx_lock:
                my_idx = idx_counter["n"]
                idx_counter["n"] += 1
            if args.max_requests and my_idx >= args.max_requests:
                controller.abort("max_requests_reached")
                return
            with records_lock:
                est = est_tokens if actual_n == 0 else actual_sum / actual_n
            limiter.acquire(est)
            if stop_flag.is_set() or controller.aborted():
                return
            res = ReqResult(idx=my_idx, channel=run.channel, mode=args.mode)
            res.launched_at = limiter.elapsed()
            res.plateau_tpm = schedule.tpm_at(res.launched_at)
            use_stream = random.random() * 100.0 < args.stream_pct
            res.stream = use_stream
            salt = cold_salt(my_idx, run.channel) if args.cache_mode == "cold" else None
            prompt, meta = build_prompt(args.input_tokens, salt)
            res.prompt_sha12 = meta["sha256_12"]
            res = send_request(
                url=args.url, key=key, model=args.model, prompt=prompt,
                max_tokens=args.max_tokens, stream=use_stream, thinking=args.thinking,
                read_timeout=args.read_timeout_s, connect_timeout=args.connect_timeout_s,
                res=res,
            )
            res.completed_at = limiter.elapsed()
            if res.prompt_tokens:
                limiter.adjust(float(res.prompt_tokens) - est)
                with records_lock:
                    actual_sum += res.prompt_tokens
                    actual_n += 1
            pidx = 0
            for i, (t0, t1, _tpm) in enumerate(schedule.segment_bounds()):
                if t0 <= res.launched_at < t1:
                    pidx = i
                    break
            else:
                pidx = max(0, len(run.plateaus) - 1)
            if run.plateaus and pidx < len(run.plateaus):
                with records_lock:
                    run.plateaus[pidx].launched += 1
            _record(run, res, controller, records_lock)
            # 计费/鉴权类致命错误交给 _record 的连续计数判定（避免单条抖动误杀）；
            # 渠道不可用/无上游仍立即停并发。
            if res.category in HARD_UNAVAILABLE and res.category not in FATAL_STOP_REASON:
                stop_flag.set()
                return

    phase_thread = threading.Thread(target=phase_clock, daemon=True)
    phase_thread.start()
    threads = [
        threading.Thread(target=worker, args=(i,), daemon=True)
        for i in range(max(1, run.concurrency))
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    stop_flag.set()
    phase_thread.join(timeout=5.0)
    run.stop_reason = controller.stop_reason
    run.duration_s = limiter.elapsed()
    run.peak_tpm = controller.window_peak()


def _run_dry_loop(
    *,
    run: ChannelRun,
    args: argparse.Namespace,
    schedule: TpmSchedule,
    controller_factory: Callable[[float | None], RunController],
) -> None:
    """零费用：虚拟时钟事件循环，调度/统计/报告链路与真实路径一致。"""
    total_budget_s = (
        args.plateau_hold_s * len(args.levels) + args.steady_duration_s
        if args.mode == "staircase"
        else args.ramp_duration_s + args.steady_duration_s
    )
    controller = controller_factory(total_budget_s)
    limiter = TpmLimiter(
        schedule,
        clock=lambda: 0.0,  # 占位，实际用虚拟时钟
    )
    ctrl_t0 = {"t": 0.0}
    controller.t0 = 0.0
    rng = random.Random(hash((run.channel, args.mode, args.cache_mode)) & 0xFFFFFFFF)
    bounds = schedule.segment_bounds()
    last = len(bounds) - 1
    for i, (t0, t1, tpm) in enumerate(bounds):
        hold = (t1 - t0) if i < last else (t1 - t0) + args.steady_duration_s
        run.plateaus.append(PlateauStat(index=i, target_tpm=tpm, hold_s=hold))

    est = float(args.input_tokens)
    actual_sum = 0.0
    actual_n = 0
    inflight: list[tuple[float, int, float, float]] = []  # (finish_t, idx, launched_t, latency_ms)
    spent = 0.0
    now = 0.0
    idx = 0
    hard_deadline = total_budget_s
    launched_ids: set[int] = set()

    while True:
        if controller.aborted():
            break
        if now >= hard_deadline:
            controller.abort("duration_elapsed")
            break
        # 完成事件（按完成时刻）
        inflight.sort()
        # 1) 若有可完成的请求，推进时间到最近完成点
        next_finish = inflight[0][0] if inflight else None
        can_launch, wait = _dry_can_afford(schedule, spent, est, now)
        if inflight and len(inflight) >= run.concurrency:
            # 只能等完成
            step_to = next_finish
        elif can_launch:
            # 立即发射
            spent += est
            idx += 1
            lat = (
                args.dry_warm_latency_ms if args.cache_mode == "warm" else args.dry_latency_ms
            ) * rng.uniform(0.92, 1.12)
            launched_ids.add(idx)
            inflight.append((now + lat / 1000.0, idx, now, lat))
            continue
        else:
            step_to = min(next_finish, now + wait) if next_finish is not None else now + wait
        # 2) 推进虚拟时间到 step_to，结算所有已完成请求
        now = max(step_to, now)
        controller.t0 = 0.0
        done = [x for x in inflight if x[0] <= now + 1e-9]
        inflight = [x for x in inflight if x[0] > now + 1e-9]
        for finish_t, ridx, launched_t, lat in done:
            finished = ReqResult(idx=ridx, channel=run.channel, mode=args.mode)
            finished.launched_at = launched_t
            finished.completed_at = finish_t
            finished.plateau_tpm = schedule.tpm_at(launched_t)
            _stub_result(
                finished,
                latency_ms=lat,
                input_tokens=args.input_tokens,
                max_tokens=args.max_tokens,
                rng=rng,
                warm=args.cache_mode == "warm",
            )
            if finished.prompt_tokens:
                spent += float(finished.prompt_tokens) - est
                actual_sum += finished.prompt_tokens
                actual_n += 1
                est = actual_sum / max(actual_n, 1)
            pidx = 0
            for i, (t0, t1, _tpm) in enumerate(bounds):
                if t0 <= launched_t < t1:
                    pidx = i
                    break
            else:
                pidx = max(0, len(run.plateaus) - 1)
            if run.plateaus and pidx < len(run.plateaus):
                run.plateaus[pidx].launched += 1
                run.plateaus[pidx].completed += 1
                if finished.category in SUCCESS_CATEGORIES:
                    run.plateaus[pidx].success += 1
            limiter.tokens_spent = spent
            controller.record(
                prompt_tokens=finished.prompt_tokens,
                ttft_ms=finished.ttft_ms,
                request_completed=True,
                now_t=finish_t,
            )
            with _IO_LOCK:
                run.requests.append(finished)
            if args.max_requests and len(run.requests) >= args.max_requests:
                controller.abort("max_requests_reached")
                break
        if not inflight and not can_launch and now >= hard_deadline:
            break
    run.stop_reason = controller.stop_reason
    run.duration_s = now
    run.peak_tpm = controller.window_peak()
    for p in run.plateaus:
        t0 = bounds[p.index][0]
        t1 = min(bounds[p.index][1], now)
        p.window_s = max(t1 - t0, 0.0)
        # 必须按「该档自己的区间」切片；传 now 会把整轮请求算进每一档
        _snapshot_plateau(run, p, since=t0, until=t1, force=True)


def _dry_can_afford(
    schedule: TpmSchedule, spent: float, need: float, now: float
) -> tuple[bool, float]:
    allowed = schedule.allowance_at(now)
    if spent + need <= allowed + 1.0:
        return True, 0.0
    return False, max(schedule.time_to_afford(spent, need, now), 0.01)


def _snapshot_plateau(
    run: ChannelRun,
    snap: PlateauStat,
    *,
    since: float,
    until: float,
    force: bool = False,
) -> None:
    lo, hi = min(since, until), max(since, until)
    reqs = [r for r in run.requests if lo <= (r.launched_at or 0.0) <= hi]
    if not reqs and not force:
        return
    snap.completed = len(reqs)
    snap.success = sum(1 for r in reqs if r.category in SUCCESS_CATEGORIES)
    snap.success_rate = round(snap.success / snap.completed, 4) if snap.completed else None
    ttfts = [r.ttft_ms for r in reqs if r.ttft_ms is not None]
    snap.ttft_p50_ms = round(percentile(ttfts, 50) or 0.0, 2) if ttfts else None
    snap.ttft_p90_ms = round(percentile(ttfts, 90) or 0.0, 2) if ttfts else None
    events = [(r.completed_at or 0.0, r.prompt_tokens) for r in reqs if r.prompt_tokens]
    if events:
        span = max(hi - lo, 1.0)
        if span >= 60.0:
            snap.peak_tpm = round(compute_peak_input_tpm(events, window_s=60.0), 2)
        else:
            # 档位不足 60s 时滑窗不满，按档内 token 折算每分钟速率（表格中 window_s 已标注）
            snap.peak_tpm = round(sum(tok for _t, tok in events) / span * 60.0, 2)
    ratios = [r.cached_tokens / r.prompt_tokens for r in reqs if r.prompt_tokens]
    snap.cached_ratio = round(sum(ratios) / len(ratios), 6) if ratios else None
    # 档内 TTFT P50 连续 3 个采样点超 SLA ⇒ degraded
    sla = _SLA_MS.get(run.channel)
    if sla and reqs:
        window = max(len(reqs) // 4, 1)
        breaches = 0
        for i in range(0, len(reqs), window):
            chunk = [r.ttft_ms for r in reqs[i : i + window] if r.ttft_ms is not None]
            if not chunk:
                continue
            p50 = percentile(chunk, 50) or 0.0
            breaches = breaches + 1 if p50 > sla else 0
            if breaches >= 3:
                snap.degraded = True
                snap.degraded_reason = f"档内 TTFT P50 连续 3 个采样点 > SLA {sla:.0f} ms"
                break


_SLA_MS: dict[int, float] = {}


def _finalize(run: ChannelRun) -> None:
    reqs = run.requests
    run.total_requests = len(reqs)
    run.success_count = sum(1 for r in reqs if r.category in SUCCESS_CATEGORIES)
    run.total_input_tokens = sum(r.prompt_tokens for r in reqs)
    counts: dict[str, int] = {}
    for r in reqs:
        counts[r.category] = counts.get(r.category, 0) + 1
    run.category_counts = dict(sorted(counts.items(), key=lambda kv: -kv[1]))
    run.ttft = pct_block(r.ttft_ms for r in reqs if r.category in SUCCESS_CATEGORIES)
    run.total_ms = pct_block(r.total_ms for r in reqs)
    if not run.peak_tpm:
        events = [(r.completed_at or 0.0, r.prompt_tokens) for r in reqs if r.prompt_tokens]
        run.peak_tpm = compute_peak_input_tpm(events, window_s=60.0)
    ratios = [r.cached_tokens / r.prompt_tokens for r in reqs if r.prompt_tokens]
    run.avg_cached_ratio = round(sum(ratios) / len(ratios), 6) if ratios else None
    wr = [r.cache_write_tokens / r.prompt_tokens for r in reqs if r.prompt_tokens]
    run.avg_cache_write_ratio = round(sum(wr) / len(wr), 6) if wr else None


# ============================================================ CLI
def parse_plateaus(text: str) -> list[float]:
    out: list[float] = []
    for part in str(text).split(","):
        part = part.strip()
        if not part:
            continue
        out.append(float(part))
    return sorted(set(out)) or [TARGET_TPM]


def build_argparser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        description="kimi-k3.1-pro · 30 万输入 · 1000 万 TPM 阶梯压测",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    p.add_argument("--channels", default=DEFAULT_CHANNELS, help="逗号分隔多渠道；逐渠道串行压测")
    p.add_argument("--model", default=DEFAULT_MODEL)
    p.add_argument("--url", default=DEFAULT_URL)
    p.add_argument("--input-tokens", type=int, default=TOKENS_PER_REQUEST)
    p.add_argument("--max-tokens", type=int, default=10)
    p.add_argument("--thinking", choices=["on", "off"], default="on")
    p.add_argument("--target-tpm", type=float, default=TARGET_TPM)
    p.add_argument("--ramp-start-tpm", type=float, default=DEFAULT_RAMP_START_TPM)
    p.add_argument("--ramp-duration-s", type=float, default=DEFAULT_RAMP_DURATION_S)
    p.add_argument("--steady-duration-s", type=float, default=DEFAULT_STEADY_DURATION_S)
    p.add_argument("--plateau-steps", default=DEFAULT_PLATEAUS)
    p.add_argument("--plateau-hold-s", type=float, default=DEFAULT_PLATEAU_HOLD_S)
    p.add_argument("--mode", choices=["ramp", "staircase"], default="staircase")
    p.add_argument("--concurrency", type=int, default=0, help="0=按目标 TPM 与实测延迟自动推导")
    p.add_argument("--cache-mode", choices=["cold", "warm"], default="cold")
    p.add_argument("--stream-pct", type=float, default=100.0)
    p.add_argument("--ttft-sla-ms", type=float, default=DEFAULT_TTFT_SLA_MS)
    p.add_argument("--max-requests", type=int, default=0)
    p.add_argument("--preflight-n", type=int, default=PREFLIGHT_N)
    p.add_argument("--read-timeout-s", type=float, default=DEFAULT_READ_TIMEOUT_S)
    p.add_argument("--connect-timeout-s", type=float, default=DEFAULT_CONNECT_TIMEOUT_S)
    p.add_argument("--stop-on-sla", action="store_true", default=False)
    p.add_argument("--dry-run", action="store_true")
    p.add_argument("--smoke", action="store_true")
    p.add_argument("--yes", action="store_true")
    p.add_argument("--out", choices=["json", "html", "both"], default="both")
    p.add_argument("--dry-latency-ms", type=float, default=30_210.0, help="dry-run 冷启动合成 TTFT")
    p.add_argument("--dry-warm-latency-ms", type=float, default=8_450.0, help="dry-run 热启动合成 TTFT")
    p.add_argument("--seed", type=int, default=0)
    return p


def resolve_schedule(args: argparse.Namespace) -> TpmSchedule:
    if args.mode == "staircase":
        levels = parse_plateaus(args.plateau_steps)
        args.levels = levels
        if args.target_tpm > levels[-1]:
            levels = levels + [args.target_tpm]
            args.levels = levels
        return TpmSchedule.staircase(levels, args.plateau_hold_s)
    args.levels = []
    return TpmSchedule.ramp(
        args.ramp_start_tpm, args.target_tpm, args.ramp_duration_s, args.target_tpm
    )


def budget_report(args: argparse.Namespace, channels: list[int]) -> dict[str, Any]:
    levels = parse_plateaus(args.plateau_steps)
    if args.target_tpm > levels[-1]:
        levels = levels + [args.target_tpm]
    if args.mode == "staircase":
        rpm_sum = sum(lv / max(args.input_tokens, 1) for lv in levels)
        req_est = rpm_sum * (args.plateau_hold_s / 60.0)
        req_est += (args.target_tpm / max(args.input_tokens, 1)) * (args.steady_duration_s / 60.0)
        duration = args.plateau_hold_s * len(levels) + args.steady_duration_s
    else:
        avg_tpm = (args.ramp_start_tpm + args.target_tpm) / 2.0
        req_est = (avg_tpm / max(args.input_tokens, 1)) * (args.ramp_duration_s / 60.0)
        req_est += (args.target_tpm / max(args.input_tokens, 1)) * (args.steady_duration_s / 60.0)
        duration = args.ramp_duration_s + args.steady_duration_s
    per_channel = int(math.ceil(req_est)) + args.preflight_n
    return {
        "channels": channels,
        "duration_s_per_channel": round(duration, 1),
        "requests_per_channel_est": per_channel,
        "requests_total_est": per_channel * len(channels),
        "input_tokens_total_est": per_channel * len(channels) * args.input_tokens,
        "note": "估算含前置 smoke 请求；实际受 TTFT/SLA/停测判据影响",
    }


# ============================================================ 报告
CSS = """
:root{
  --bg:#090d12;--card:#131821;--card-alt:#1a222f;--line:#242f3e;--txt:#e6edf3;
  --dim:#8b949e;--ok:#2ea043;--bad:#f85149;--warn:#d29922;--acc:#58a6ff;--purple:#bc8cff;
}
*{box-sizing:border-box;}
body{margin:0;padding:30px 40px 100px;background:var(--bg);color:var(--txt);
  font:14px/1.65 -apple-system,BlinkMacSystemFont,"Segoe UI","PingFang SC","Microsoft YaHei",sans-serif;}
.top-banner{border-bottom:1px solid var(--line);padding-bottom:24px;margin-bottom:28px;}
h1{font-size:26px;margin:0 0 10px;color:#fff;font-weight:700;}
.tagline{color:var(--dim);font-size:13.5px;line-height:1.6;}
.meta-pills{display:flex;gap:10px;flex-wrap:wrap;margin-top:14px;}
.meta-pill{background:#18202c;border:1px solid var(--line);padding:4px 12px;border-radius:6px;
  font-size:12.5px;color:var(--dim);}
.meta-pill b{color:var(--txt);}
.hero-cards{display:grid;grid-template-columns:repeat(auto-fit,minmax(240px,1fr));gap:16px;margin:24px 0;}
.hero-card{background:var(--card);border:1px solid var(--line);border-radius:10px;padding:18px 22px;
  border-top:3px solid var(--acc);}
.hero-card .k{font-size:12px;color:var(--dim);text-transform:uppercase;margin-bottom:6px;}
.hero-card .v{font-size:22px;font-weight:700;}
.hero-card .sub{font-size:12px;color:var(--dim);margin-top:6px;}
h2{font-size:18px;margin:40px 0 16px;padding-left:12px;border-left:4px solid var(--acc);
  color:#fff;display:flex;align-items:center;gap:10px;}
h3{font-size:15px;margin:26px 0 12px;color:#fff;}
table{width:100%;border-collapse:collapse;background:var(--card);border:1px solid var(--line);
  border-radius:10px;overflow:hidden;margin:16px 0 28px;}
th,td{padding:11px 13px;text-align:left;border-bottom:1px solid var(--line);font-size:13px;}
th{background:#18202c;color:var(--dim);font-weight:600;}
tr:hover td{background:rgba(255,255,255,0.015);}
code,.mono{font-family:"JetBrains Mono",Consolas,monospace;font-size:12px;}
.badge{display:inline-block;padding:2px 8px;border-radius:12px;font-size:11.5px;font-weight:600;}
.b-ok{background:rgba(46,160,67,0.15);color:#56d364;border:1px solid rgba(46,160,67,0.3);}
.b-bad{background:rgba(248,81,73,0.15);color:#ff7b72;border:1px solid rgba(248,81,73,0.3);}
.b-warn{background:rgba(210,153,34,0.15);color:#e3b341;border:1px solid rgba(210,153,34,0.3);}
.b-zero{background:rgba(139,148,158,0.15);color:#8b949e;border:1px solid rgba(139,148,158,0.3);}
.b-acc{background:rgba(88,166,255,0.15);color:#79c0ff;border:1px solid rgba(88,166,255,0.3);}
.packet{background:var(--card);border:1px solid var(--line);border-radius:8px;margin-bottom:18px;overflow:hidden;}
.case-header{background:#18202c;padding:10px 16px;display:flex;justify-content:space-between;
  align-items:center;border-bottom:1px solid var(--line);gap:16px;flex-wrap:wrap;}
.case-tag{font-weight:700;font-size:13px;color:#fff;}
.case-metrics{font-family:"JetBrains Mono",Consolas,monospace;font-size:12px;color:var(--dim);}
pre{margin:0;padding:14px 16px;background:#0d1217;color:#c9d1d9;font-size:11.5px;line-height:1.55;
  overflow-x:auto;white-space:pre-wrap;word-break:break-all;max-height:320px;}
.alert{border-radius:8px;padding:14px 18px;margin:18px 0;font-size:13px;line-height:1.7;}
.alert.ok{background:rgba(46,160,67,0.06);border:1px solid rgba(46,160,67,0.35);}
.alert.bad{background:rgba(248,81,73,0.06);border:1px solid rgba(248,81,73,0.35);}
.alert.warn{background:rgba(210,153,34,0.06);border:1px solid rgba(210,153,34,0.35);}
.alert b{color:#fff;}
.dim{color:var(--dim);}
.footer{margin-top:50px;padding-top:18px;border-top:1px solid var(--line);color:var(--dim);font-size:12px;}
"""


def _esc(v: Any) -> str:
    return html_mod.escape("" if v is None else str(v))


def _fmt_int(v: Any) -> str:
    try:
        return f"{int(v):,}"
    except (TypeError, ValueError):
        return "—"


def _fmt_float(v: Any, nd: int = 1, suffix: str = "") -> str:
    if v is None:
        return "—"
    try:
        return f"{float(v):,.{nd}f}{suffix}"
    except (TypeError, ValueError):
        return "—"


def _badge(text: str, cls: str = "b-zero") -> str:
    return f'<span class="badge {cls}">{_esc(text)}</span>'


def _verdict(run: ChannelRun, args: argparse.Namespace) -> tuple[str, str, str]:
    """返回 (verdict_text, badge_cls, reason)。"""
    if not run.available:
        return "不可压测", "b-bad", run.skip_reason or "渠道不可用"
    sr = (run.success_count / run.total_requests) if run.total_requests else 0.0
    reached = run.peak_tpm >= args.target_tpm
    sla_ok = (run.ttft.get("p50") is None) or (run.ttft["p50"] <= args.ttft_sla_ms)
    if reached and sr >= 0.99:
        return "达标", "b-ok", f"Peak 60s {_fmt_int(run.peak_tpm)} TPM ≥ 目标；成功率 {sr:.2%}"
    if reached and sr < 0.99:
        return "部分达标", "b-warn", f"TPM 达标但成功率 {sr:.2%} < 99%"
    if not reached and sr >= 0.99:
        return "未达标", "b-warn", (
            f"Peak 60s {_fmt_int(run.peak_tpm)} TPM < 目标 {_fmt_int(args.target_tpm)}；"
            f"服务稳定（成功率 {sr:.2%}），瓶颈在上游算力/限速"
            + ("；TTFT P50 超 SLA" if not sla_ok else "")
        )
    return "未达标", "b-bad", f"Peak {_fmt_int(run.peak_tpm)} TPM 且成功率 {sr:.2%}"


def build_html(
    runs: list[ChannelRun], args: argparse.Namespace, payload: dict[str, Any], *, mode_label: str
) -> str:
    ts = payload["meta"]["started_at"]
    ch_ids = [r.channel for r in runs]
    title = f"渠道 {'/'.join(str(c) for c in ch_ids)} · 30万输入 kimi-k3.1-pro 1000万 TPM 阶梯压测报告"

    parts: list[str] = []
    parts.append(
        f'<!DOCTYPE html><html lang="zh-CN"><head><meta charset="utf-8">'
        f"<title>{_esc(title)}</title><style>{CSS}</style></head><body>"
    )
    parts.append('<div class="top-banner">')
    parts.append(f"<h1>{_esc(title)}</h1>")
    parts.append(
        '<div class="tagline">'
        "单请求输入 300,000 tokens · max_tokens=10 · 思考开启 · 目标 10,000,000 TPM。"
        "TPM 口径为「以请求完成时刻为右端点的 60s 滑窗内 input token 总和」（对齐 MTB / "
        "<code>compute_peak_input_tpm()</code> / <code>RunController</code>）。"
        "思考开启叠加 max_tokens=10 时 10 个 completion tokens 全部被 reasoning 消耗，"
        "<code>finish_reason=length</code> 且 <code>content</code> 为空属预期行为，"
        "归类 <code>expected_thinking_truncated</code>，计为成功。"
        "</div>"
    )
    pills = [
        ("运行模式", mode_label),
        ("模型", args.model),
        ("网关", args.url),
        ("输入 tokens", _fmt_int(args.input_tokens)),
        ("max_tokens", args.max_tokens),
        ("思考", args.thinking),
        ("缓存模式", args.cache_mode),
        ("调度模式", args.mode),
        ("目标 TPM", _fmt_int(args.target_tpm)),
        ("TTFT SLA", f"{int(args.ttft_sla_ms)} ms"),
        ("开始时间", ts),
        ("读超时", f"{int(args.read_timeout_s)} s"),
    ]
    parts.append('<div class="meta-pills">')
    for k, v in pills:
        parts.append(f'<div class="meta-pill">{_esc(k)} <b>{_esc(v)}</b></div>')
    parts.append("</div></div>")

    # ---- ① KPI 卡片
    parts.append("<h2>① 渠道 KPI 总览</h2>")
    parts.append('<div class="hero-cards">')
    for run in runs:
        sr = (run.success_count / run.total_requests) if run.total_requests else 0.0
        cr = run.avg_cached_ratio
        parts.append(
            f'<div class="hero-card"><div class="k">渠道 {run.channel} · Peak 60s Input TPM</div>'
            f'<div class="v">{_fmt_int(run.peak_tpm)}</div>'
            f'<div class="sub">{"≥ 目标 10M" if run.peak_tpm >= args.target_tpm else "低于目标 10M"}'
            f" · 并发 {run.concurrency} · 停测 {_esc(run.stop_reason or '—')}</div></div>"
        )
        parts.append(
            f'<div class="hero-card"><div class="k">渠道 {run.channel} · TTFT P50 / P90 / P99</div>'
            f'<div class="v">{_fmt_float(run.ttft.get("p50"), 0)} ms</div>'
            f'<div class="sub">P90 {_fmt_float(run.ttft.get("p90"), 0)} ms · '
            f'P99 {_fmt_float(run.ttft.get("p99"), 0)} ms · n={run.ttft.get("n", 0)}</div></div>'
        )
        parts.append(
            f'<div class="hero-card"><div class="k">渠道 {run.channel} · 成功率</div>'
            f'<div class="v">{sr:.2%}</div>'
            f'<div class="sub">成功 {run.success_count} / 总 {run.total_requests}</div></div>'
        )
        parts.append(
            f'<div class="hero-card"><div class="k">渠道 {run.channel} · 平均 cached_tokens 占比</div>'
            f'<div class="v">{("—" if cr is None else f"{cr*100:.2f}%")}</div>'
            f'<div class="sub">cache_write 占比 '
            f'{("—" if run.avg_cache_write_ratio is None else f"{run.avg_cache_write_ratio*100:.2f}%")}'
            f" · 模式 <b>{_esc(run.cache_mode)}</b></div></div>"
        )
        parts.append(
            f'<div class="hero-card"><div class="k">渠道 {run.channel} · 总消耗 input tokens</div>'
            f'<div class="v">{_fmt_int(run.total_input_tokens)}</div>'
            f'<div class="sub">请求 {run.total_requests} · 时长 {run.duration_s:.1f}s</div></div>'
        )
    parts.append("</div>")

    # ---- 冷/热模式声明
    parts.append("<h2>② 缓存模式声明与并发推导</h2>")
    parts.append(
        '<div class="alert warn"><b>cold 与 warm 的 TPM 结论不可混谈。</b>'
        "cold 模式每请求在 prompt 头部注入唯一盐 <code>COLD_&lt;uuid&gt;</code> 强制 cache miss，"
        "测的是真实 300k prefill 算力；warm 模式所有请求共享同一 300k 前缀，测的是缓存命中后的网关吞吐。</div>"
    )
    parts.append("<table><thead><tr><th>渠道</th><th>缓存模式</th><th>实测 cached/prompt</th>"
                 "<th>warm 预热校验</th><th>并发来源</th><th>并发</th><th>前置 P50</th></tr></thead><tbody>")
    for run in runs:
        parts.append(
            f"<tr><td><b>{run.channel}</b></td>"
            f"<td>{_badge(run.cache_mode, 'b-acc' if run.cache_mode == 'cold' else 'b-warn')}</td>"
            f"<td>{('—' if run.avg_cached_ratio is None else f'{run.avg_cached_ratio*100:.4f}%')}</td>"
            f"<td>{('—' if run.warmup_cached_ratio is None else f'{run.warmup_cached_ratio*100:.4f}%')}</td>"
            f"<td>{_esc(run.concurrency_source or '—')}</td>"
            f"<td>{run.concurrency}</td>"
            f"<td>{_fmt_float(run.preflight_p50_ms, 0, ' ms')}</td></tr>"
        )
    parts.append("</tbody></table>")

    # ---- ③ 阶梯曲线表
    parts.append("<h2>③ 阶梯档位实测表（档位 vs 实测 TPM vs TTFT vs 成功率）</h2>")
    for run in runs:
        parts.append(f"<h3>渠道 {run.channel}</h3>")
        if not run.plateaus:
            parts.append('<p class="dim">无阶梯数据（渠道不可压测或未进入压测阶段）。</p>')
            continue
        parts.append(
            "<table><thead><tr><th>档位</th><th>目标 TPM</th><th>保持(s)</th><th>发起</th>"
            "<th>完成</th><th>实测 Peak TPM</th><th>TTFT P50 (ms)</th><th>TTFT P90 (ms)</th>"
            "<th>成功率</th><th>cached 占比</th><th>状态</th></tr></thead><tbody>"
        )
        for p in run.plateaus:
            if p.launched == 0 and p.completed == 0:
                continue
            state = _badge("degraded", "b-warn") if p.degraded else _badge("ok", "b-ok")
            if p.degraded and p.degraded_reason:
                state = f'{state}<div class="dim" style="font-size:11px">{_esc(p.degraded_reason)}</div>'
            parts.append(
                f"<tr><td>#{p.index}</td><td>{_fmt_int(p.target_tpm)}</td>"
                f"<td>{_fmt_float(p.hold_s, 0)}</td><td>{p.launched}</td><td>{p.completed}</td>"
                f"<td>{_fmt_int(p.peak_tpm)}</td>"
                f"<td>{_fmt_float(p.ttft_p50_ms, 0)}</td><td>{_fmt_float(p.ttft_p90_ms, 0)}</td>"
                f"<td>{('—' if p.success_rate is None else f'{p.success_rate:.2%}')}</td>"
                f"<td>{('—' if p.cached_ratio is None else f'{p.cached_ratio*100:.3f}%')}</td>"
                f"<td>{state}</td></tr>"
            )
        parts.append("</tbody></table>")

    # ---- ④ 失败用例原始报文
    parts.append("<h2>④ 失败用例原始报文片段与 request id</h2>")
    for run in runs:
        fails = [r for r in run.requests if r.category not in SUCCESS_CATEGORIES]
        if not run.requests and not run.available:
            pre = run.preflight
            parts.append(f"<h3>渠道 {run.channel} · 前置预检未通过</h3>")
            for item in pre:
                parts.append(
                    '<div class="packet">'
                    f'<div class="case-header"><span class="case-tag">预检 #{item.get("idx")} '
                    f'{_badge(str(item.get("category")), "b-bad")}</span>'
                    f'<span class="case-metrics">HTTP {_esc(item.get("status"))} · '
                    f'request id <code>{_esc(item.get("request_id") or "（响应头未回传）")}</code></span></div>'
                    f'<pre>{_esc(json.dumps(item, ensure_ascii=False, indent=2))}</pre></div>'
                )
            continue
        parts.append(f"<h3>渠道 {run.channel} · 失败 {len(fails)} / 总 {len(run.requests)}</h3>")
        if not fails:
            parts.append('<p class="dim">无失败用例（全部归类为 ok / ok_with_content）。</p>')
            continue
        for r in fails[:20]:
            detail = {
                "error_code": r.error_code,
                "error_message": r.error_message,
                "finish_reason": r.finish_reason,
                "status": r.status,
                "usage": r.usage,
                "raw_snippet": r.raw_snippet,
                "sample_chunks": r.sample_chunks,
            }
            detail = {k: v for k, v in detail.items() if v}
            parts.append(
                '<div class="packet">'
                f'<div class="case-header">'
                f'<span class="case-tag">#{r.idx} {_badge(r.category, "b-bad")}</span>'
                f'<span class="case-metrics">HTTP {_esc(r.status)} · TTFT '
                f'{_fmt_float(r.ttft_ms, 0, " ms")} · 总 {_fmt_float(r.total_ms, 0, " ms")} · '
                f'request id <code>{_esc(r.request_id or "（未回传）")}</code></span></div>'
                f'<pre>{_esc(json.dumps(detail, ensure_ascii=False, indent=2))}</pre></div>'
            )

    # ---- ⑤ 结论与达标判定
    parts.append("<h2>⑤ 结论与达标判定</h2>")
    parts.append(
        "<table><thead><tr><th>渠道</th><th>判定</th><th>Peak 60s TPM</th><th>成功率</th>"
        "<th>TTFT P50</th><th>停测原因</th><th>依据</th></tr></thead><tbody>"
    )
    for run in runs:
        verdict, cls, reason = _verdict(run, args)
        sr = (run.success_count / run.total_requests) if run.total_requests else None
        parts.append(
            f"<tr><td><b>{run.channel}</b></td><td>{_badge(verdict, cls)}</td>"
            f"<td>{_fmt_int(run.peak_tpm)}</td>"
            f"<td>{('—' if sr is None else f'{sr:.2%}')}</td>"
            f"<td>{_fmt_float(run.ttft.get('p50'), 0, ' ms')}</td>"
            f"<td><code>{_esc(run.stop_reason or '—')}</code></td>"
            f"<td>{_esc(reason)}</td></tr>"
        )
    parts.append("</tbody></table>")

    notes: list[str] = []
    for run in runs:
        for n in run.notes:
            notes.append(f"渠道 {run.channel}：{n}")
    if notes:
        parts.append("<h3>工程备注</h3><ul>")
        for n in notes:
            parts.append(f"<li>{_esc(n)}</li>")
        parts.append("</ul>")

    parts.append(
        '<div class="footer">'
        f"生成脚本 <code>replay_bench/kimi_k3_1_300k_tpm_bench.py</code> · "
        f"JSON 明细 <code>{_esc(Path(payload['meta']['json_path']).name)}</code> · "
        f"运行模式 {_esc(mode_label)} · 凭据脱敏（前 7 位 + 后 4 位）· "
        "报告口径：输入 TPM 以请求完成时刻为右端点的 60s 滑窗峰值。"
        "</div></body></html>"
    )
    return "".join(parts)


# ============================================================ main
def main(argv: list[str] | None = None) -> int:
    args = build_argparser().parse_args(argv)
    if args.seed:
        random.seed(args.seed)

    channels: list[int] = []
    for part in str(args.channels).split(","):
        part = part.strip()
        if part.isdigit():
            channels.append(int(part))
    if not channels:
        print("[FATAL] --channels 解析失败，需要逗号分隔的渠道号", file=sys.stderr)
        return 2

    if args.smoke:
        # 冒烟总真实请求数严格封顶 SMOKE_TOTAL_REQUESTS（含前置预检），默认 2
        total = max(int(SMOKE_TOTAL_REQUESTS), 1)
        args.preflight_n = max(1, total - 1)
        args.max_requests = max(1, total - args.preflight_n)
        args.read_timeout_s = max(args.read_timeout_s, SMOKE_READ_TIMEOUT_S)
        # 冒烟只验真实请求链路，不验爬坡：调度压成单档 = target TPM，
        # 否则首档 300k TPM 需空等 60s 才攒够 300k token 额度。
        args.plateau_steps = str(int(args.target_tpm))

    dry = bool(args.dry_run)
    if dry:
        mode_label = "dry-run（零费用 · 虚拟时钟）"
    elif args.smoke:
        mode_label = "smoke（真实请求 · 低成本冒烟）"
    else:
        mode_label = "full（真实压测）"

    # ---- 费用/预算闸门
    budget = budget_report(args, channels)
    print("=" * 78)
    print("kimi-k3.1-pro · 300k 输入 · 1000万 TPM 阶梯压测")
    print(f"  模式          : {mode_label}")
    print(f"  渠道          : {', '.join(str(c) for c in channels)}")
    print(f"  模型 / 网关   : {args.model} @ {args.url}")
    print(f"  单请求输入     : {args.input_tokens:,} tokens · max_tokens={args.max_tokens}"
          f" · thinking={args.thinking}")
    print(f"  缓存模式      : {args.cache_mode}（cold 与 warm 的 TPM 结论不可混谈）")
    print(f"  调度          : {args.mode}"
          + (f" · 档位 {parse_plateaus(args.plateau_steps)} · 每档 {args.plateau_hold_s}s"
             if args.mode == "staircase"
             else f" · {args.ramp_start_tpm:,.0f}→{args.target_tpm:,.0f} TPM / {args.ramp_duration_s}s"))
    print(f"  预估          : 单渠道 ~{budget['requests_per_channel_est']} 请求 / "
          f"{budget['duration_s_per_channel']:.0f}s；合计 ~{budget['requests_total_est']} 请求 / "
          f"~{budget['input_tokens_total_est']:,} input tokens")
    print(f"  并发          : {args.concurrency if args.concurrency else '自动推导'}")
    print("=" * 78)

    if not dry and not args.smoke and not args.yes:
        print("[GATE] 未提供 --yes：以上为付费压测预算，已停止。")
        print("       确认预算后重新执行并追加 --yes；或先用 --dry-run / --smoke 验证。")
        return 2

    schedule = resolve_schedule(args)
    _SLA_MS.update({c: args.ttft_sla_ms for c in channels})

    bus = base_admin_key()
    print(f"[*] 凭据就绪（脱敏）：{mask_key(bus)}  · 逐渠道 Pin → "
          f"{', '.join(str(c) for c in channels)}")

    def controller_factory(budget_s: float | None) -> RunController:
        return RunController(
            target_tpm=args.target_tpm,
            ttft_sla_ms=args.ttft_sla_ms,
            max_requests=args.max_requests or None,
            hard_deadline_s=budget_s,
        )

    started_at = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    runs: list[ChannelRun] = []
    for ch in channels:
        print(f"\n{'-' * 78}\n>>> 渠道 {ch}")
        run = bench_channel(
            channel=ch, args=args, schedule=schedule,
            controller_factory=controller_factory, dry=dry,
        )
        runs.append(run)
        if not run.available:
            print(f"    [!] 不可压测：{run.skip_reason}")
            continue
        sr = (run.success_count / run.total_requests) if run.total_requests else 0.0
        print(f"    [+] 完成 {run.total_requests} 请求 · 成功率 {sr:.2%} · "
              f"Peak 60s TPM {run.peak_tpm:,.0f} · TTFT P50 "
              f"{(run.ttft.get('p50') or 0):,.0f} ms · 停测 {run.stop_reason}")
        print(f"        总 input tokens {run.total_input_tokens:,} · "
              f"cached 占比 "
              f"{'—' if run.avg_cached_ratio is None else f'{run.avg_cached_ratio*100:.4f}%'}"
              f" · 并发 {run.concurrency}（{run.concurrency_source}）")
        print(f"        脱敏 Key {run.key_masked}")

    # ---- 输出
    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    json_path = RESULTS_DIR / f"kimi_k3_1_300k_tpm_bench_{ts}.json"
    payload: dict[str, Any] = {
        "meta": {
            "script": "replay_bench/kimi_k3_1_300k_tpm_bench.py",
            "started_at": started_at,
            "finished_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "mode": mode_label,
            "dry_run": dry,
            "smoke": bool(args.smoke),
            "model": args.model,
            "url": args.url,
            "channels": channels,
            "input_tokens_target": args.input_tokens,
            "max_tokens": args.max_tokens,
            "thinking": args.thinking,
            "cache_mode": args.cache_mode,
            "scheduler_mode": args.mode,
            "target_tpm": args.target_tpm,
            "ttft_sla_ms": args.ttft_sla_ms,
            "plateaus": parse_plateaus(args.plateau_steps),
            "plateau_hold_s": args.plateau_hold_s,
            "ramp_start_tpm": args.ramp_start_tpm,
            "ramp_duration_s": args.ramp_duration_s,
            "steady_duration_s": args.steady_duration_s,
            "stream_pct": args.stream_pct,
            "max_requests": args.max_requests,
            "budget": budget,
            "tpm_window_s": TPM_WINDOW_S,
            "json_path": str(json_path),
            "success_definition": (
                "(expected_thinking_truncated + ok_with_content) / total；"
                "HTTP 200 + finish_reason=length + reasoning_tokens>0 + content 空 ⇒ 成功"
            ),
        },
        "channels": [r.summary() for r in runs],
        "requests": {
            str(r.channel): [x.to_dict() for x in r.requests] for r in runs
        },
    }
    if args.out in ("json", "both"):
        json_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"\n[*] JSON → {json_path}")

    if args.out in ("html", "both"):
        ch_tag = "_".join(str(c) for c in channels)
        html_path = REPORTS_DIR / f"channel_{ch_tag}_300k_tpm_bench.html"
        REPORTS_DIR.mkdir(parents=True, exist_ok=True)
        html_path.write_text(
            build_html(runs, args, payload, mode_label=mode_label), encoding="utf-8"
        )
        print(f"[*] HTML → {html_path}")

    # ---- 终端结论
    print(f"\n{'=' * 78}\n结论")
    for run in runs:
        verdict, _cls, reason = _verdict(run, args)
        print(f"  渠道 {run.channel}: {verdict} — {reason}")
    print("=" * 78)
    return 0


if __name__ == "__main__":
    sys.exit(main())
