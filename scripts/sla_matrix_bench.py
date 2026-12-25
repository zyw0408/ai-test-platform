#!/usr/bin/env python3
# -*- coding: utf-8 -*-
r"""SLA 档位矩阵压测：按「输入档位 × 并发」发流式请求，统计首字 TTFT 与解码速率，
并与 SLA 基准（90% 视为达标）逐项对照。

对齐的基准口径（与监控周报同口径）
---------------------------------
档位 ≤128K      ：P50 TTFT 1.05s、P95 TTFT 1.54s
档位 128K–200K  ：P50 TTFT 1.40s、P50 Rate 250.20 t/s
档位 200K–1M    ：P50 TTFT 1.78s、P5  Rate 188.70 t/s

比例口径与周报一致：
    TTFT 类：基准 / 实测 × 100%（越小越好，≥90% 达标）
    Rate 类：实测 / 基准 × 100%（越大越好，≥90% 达标）

设计要点
--------
1. 输入规模靠一次极小标定请求反推「每行 token 数」，再线性放大，所以 --combo 128k:32
   里的 128k 是实测口径（131072 token），不是估算。
2. 每轮填充文本用独立随机种子（首行带唯一 tag），轮间无公共前缀 → cached_tokens 应为 0，
   避免命中前缀缓存把 TTFT 测成虚假达标。命中轮会在汇总里单列。
3. 并发按波组织：一个组合内 concurrency 路同波并发，波间串行；样本数 = max(min-samples, concurrency)。
4. 每组都记录 P50/P95（TTFT）与 P50/P5（Rate），失败请求不进统计但单列原始错误串。

用法
----
    # 看计划（不发请求）
    python scripts/sla_matrix_bench.py --site global --pin-channel 751 \
        --model deepseek-v4.1-flash-1214 --preset sla16 --dry-run

    # 真跑 16 组
    python scripts/sla_matrix_bench.py --site global --pin-channel 751 \
        --model deepseek-v4.1-flash-1214 --preset sla16 \
        --out reports/2026-12/751_deepseek-v4.1-flash-1214_sla_matrix.json

    # 只跑一组
    python scripts/sla_matrix_bench.py --pin-channel 751 --combo 64k:32

    # 离线自检
    python scripts/sla_matrix_bench.py --self-test

凭据：--pin-channel 时用站点令牌拼占位（<TOKEN>-<渠道号>），任何 Key 都不打印、不落盘。
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import pathlib
import random
import statistics
import sys
import threading
import time
import urllib.error
import urllib.request

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

WORDS = (
    "willow cedar birch maple pine oak elm ash fir spruce juniper larch aspen poplar "
    "beech hazel alder willow birch maple pine oak elm ash fir spruce cedar"
).split()
TASK_TMPL = "Answer with exactly: ROUND-{n} OK"
SHARED_SEED = 0x5EED

# 档位名 → 目标输入 token（按 1k=1024 计）
TIERS = {
    "1k": 1024, "9k": 9216, "16k": 16384, "32k": 32768,
    "64k": 65536, "128k": 131072, "200k": 204800, "512k": 524288,
}

# SLA 基准：按输入规模选带
# (band_id, 上界 token, P50 TTFT 基准 s, P95 TTFT 基准 s, Rate 基准 t/s, Rate 用哪个分位)
BANDS = (
    ("A_<=128K", 131072, 1.05, 1.54, None, None),
    ("B_128K-200K", 204800, 1.40, None, 250.20, "p50"),
    ("C_200K-1M", 10 ** 9, 1.78, None, 188.70, "p5"),
)

# 周报里 16 项不达标的组合（档位:并发）
PRESET_SLA16 = [
    "128k:1", "128k:8", "128k:32",
    "16k:128", "1k:128",
    "200k:1", "200k:8", "200k:16",
    "32k:64", "32k:128",
    "512k:1", "512k:8",
    "64k:1", "64k:32", "64k:64",
    "9k:128",
]

PASS_RATIO = 90.0  # 达标线：基准的 90%


# --------------------------------------------------------------------------- 凭据
def _pin(raw: str, channel: int) -> str:
    head = raw.strip()
    tail = head.rsplit("-", 1)
    if len(tail) == 2 and tail[1].isdigit():
        head = tail[0]
    return "%s-%d" % (head, channel)


def pinned_key_for_channel(channel: int, site: str = "cn") -> str:
    raw = resolve_token(site)
    if not raw:
        raise SystemExit("未配置站点令牌 PINDU_%s_TOKEN（.secrets/sites.env 或环境变量）"
                         % normalize_site(site).upper())
    return _pin(raw, channel)


def resolve_token(site: str) -> str:
    from site_creds import resolve

    return resolve(site, "token") or resolve(site, "pat") or ""


# --------------------------------------------------------------------------- 填充文本
def build_filler(rng: random.Random, lines: int, tag: str) -> str:
    out = ["PREFIX-%s unique per round" % tag]
    for i in range(lines):
        out.append("%05d %s" % (i, " ".join(rng.choice(WORDS) for _ in range(10))))
    return "\n".join(out)


# --------------------------------------------------------------------------- SSE
class SseStats:
    __slots__ = ("t_first", "t_first_content", "t_last", "text", "events", "usage",
                 "finish", "chunks", "reasoning_chars")

    def __init__(self) -> None:
        self.t_first = None          # 首个 SSE data 事件（含 reasoning）
        self.t_first_content = None  # 首个正文增量
        self.t_last = None           # 最后一个带 delta 的事件
        self.text = ""
        self.events = 0
        self.usage = {}
        self.finish = None
        self.chunks = 0              # 带 delta 的 chunk 数（无 usage 时兜底估 token）
        self.reasoning_chars = 0


def parse_sse(lines, t0: float) -> SseStats:
    st = SseStats()
    for raw in lines:
        line = raw.decode("utf-8", "replace") if isinstance(raw, bytes) else raw
        line = line.strip()
        if not line or not line.startswith("data:"):
            continue
        payload = line[5:].strip()
        if payload == "[DONE]":
            continue
        try:
            obj = json.loads(payload)
        except json.JSONDecodeError:
            continue
        now = (time.perf_counter() - t0) * 1000.0
        st.events += 1
        if st.t_first is None:
            st.t_first = now
        if obj.get("usage"):
            st.usage = obj["usage"]
        for ch in obj.get("choices") or []:
            if not isinstance(ch, dict):
                continue
            if ch.get("finish_reason"):
                st.finish = ch["finish_reason"]
            delta = ch.get("delta") or {}
            rc = delta.get("reasoning_content")
            ct = delta.get("content")
            if rc:
                st.reasoning_chars += len(rc)
            if ct:
                st.text += ct
                if st.t_first_content is None:
                    st.t_first_content = now
            if rc or ct:
                st.chunks += 1
                st.t_last = now
    return st


# --------------------------------------------------------------------------- 单请求
def one_request(cfg: dict, idx: int, filler_lines: int, salt: int = 0) -> dict:
    """salt 让不同组合的填充文本彻底不同（否则同档位不同并发的组合会互相命中前缀缓存）。"""
    seed = 0xA50000 + salt * 100003 + idx * 7919
    rng = random.Random(seed)
    filler = build_filler(rng, filler_lines, "%08x" % (seed & 0xFFFFFFFF))
    messages = [
        {"role": "system", "content": filler},
        {"role": "user", "content": TASK_TMPL.format(n=idx)},
    ]
    body = {
        "model": cfg["model"],
        "messages": messages,
        "max_tokens": cfg["max_tokens"],
        "stream": True,
        "stream_options": {"include_usage": True},
    }
    if cfg["reasoning_effort"]:
        body["reasoning_effort"] = cfg["reasoning_effort"]

    url = cfg["url"].rstrip("/") + "/chat/completions"
    payload = json.dumps(body, ensure_ascii=False).encode("utf-8")

    attempts = max(int(cfg.get("retry_429", 0)), 0) + 1
    rec: dict = {}
    for attempt in range(1, attempts + 1):
        rec = _attempt(cfg, url, payload, idx)
        rec["attempt"] = attempt
        rec["throttled"] = False
        if rec.get("http") == 429 and attempt < attempts:
            wait = float(cfg.get("retry_wait", 20.0)) * (2 ** (attempt - 1))
            rec["throttled"] = True
            print("    [429] 第 %d 次被限流，等待 %.0fs 重试" % (attempt, wait), flush=True)
            time.sleep(wait)
            continue
        if attempt > 1:
            rec["throttled"] = True
        break
    return rec


def _attempt(cfg: dict, url: str, payload: bytes, idx: int) -> dict:
    req = urllib.request.Request(
        url,
        data=payload,
        headers={
            "Authorization": "Bearer " + cfg["key"],
            "Content-Type": "application/json",
            "Accept": "text/event-stream",
        },
        method="POST",
    )
    rec = {"idx": idx, "http": None, "ttft_ms": None, "ttft_content_ms": None,
           "total_ms": None, "decode_ms": None, "prompt_tokens": None,
           "completion_tokens": None, "cached_tokens": None, "reasoning_tokens": None,
           "decode_tps": None, "e2e_tps": None, "finish": None, "events": 0,
           "error": None, "request_id": None}
    t0 = time.perf_counter()
    try:
        with urllib.request.urlopen(req, timeout=cfg["timeout"]) as resp:
            rec["http"] = resp.status
            rec["request_id"] = (resp.headers.get("x-oneapi-request-id")
                                 or resp.headers.get("x-request-id")
                                 or resp.headers.get("request-id"))
            st = parse_sse(resp, t0)
        rec["total_ms"] = (time.perf_counter() - t0) * 1000.0
        rec["ttft_ms"] = st.t_first
        rec["ttft_content_ms"] = st.t_first_content
        rec["events"] = st.events
        rec["finish"] = st.finish
        u = st.usage or {}
        det = u.get("prompt_tokens_details") or {}
        rec["prompt_tokens"] = u.get("prompt_tokens")
        rec["completion_tokens"] = u.get("completion_tokens")
        rec["cached_tokens"] = det.get("cached_tokens", u.get("cached_tokens"))
        rec["reasoning_tokens"] = (u.get("completion_tokens_details") or {}).get("reasoning_tokens")
        if st.t_first is not None and st.t_last is not None and st.t_last > st.t_first:
            rec["decode_ms"] = st.t_last - st.t_first
            ct = rec["completion_tokens"] or st.chunks
            if ct and rec["decode_ms"] > 0:
                rec["decode_tps"] = ct / (rec["decode_ms"] / 1000.0)
                rec["e2e_tps"] = ct / (rec["total_ms"] / 1000.0)
        if st.t_first is None:
            rec["error"] = "无 SSE data 事件"
    except urllib.error.HTTPError as exc:
        rec["total_ms"] = (time.perf_counter() - t0) * 1000.0
        rec["http"] = exc.code
        rec["error"] = "HTTP %s %s" % (exc.code, exc.read().decode("utf-8", "replace")[:300])
    except Exception as exc:  # noqa: BLE001
        rec["total_ms"] = (time.perf_counter() - t0) * 1000.0
        rec["error"] = "%s: %s" % (type(exc).__name__, str(exc)[:200])
    return rec


# --------------------------------------------------------------------------- 标定
def calibrate(cfg: dict, target: int, log) -> tuple[int, float]:
    probe_lines = 200
    rec = one_request(cfg, 0, probe_lines)
    got = rec.get("prompt_tokens")
    if not got:
        raise SystemExit("标定请求失败，无法确定填充规模：%s" % (rec.get("error") or rec.get("http")))
    per_line = max((got - 40) / float(probe_lines), 1.0)
    lines = max(int(round((target - 40) / per_line)), 1)
    log("标定：%d 行 → prompt_tokens=%d（约 %.2f token/行）；目标 %d → %d 行"
        % (probe_lines, got, per_line, target, lines))
    return lines, per_line


# --------------------------------------------------------------------------- 统计
def pct(vals: list[float], p: float) -> float | None:
    vals = sorted(v for v in vals if isinstance(v, (int, float)))
    if not vals:
        return None
    if len(vals) == 1:
        return float(vals[0])
    k = (len(vals) - 1) * p
    lo, hi = int(k), min(int(k) + 1, len(vals) - 1)
    return vals[lo] + (vals[hi] - vals[lo]) * (k - lo)


def stat_block(vals: list[float]) -> dict:
    vals = [v for v in vals if isinstance(v, (int, float))]
    if not vals:
        return {}
    return {"n": len(vals), "min": min(vals), "p5": pct(vals, 0.05), "p50": pct(vals, 0.50),
            "p95": pct(vals, 0.95), "max": max(vals), "mean": statistics.fmean(vals)}


def band_of(tokens: int):
    for band in BANDS:
        if tokens <= band[1]:
            return band
    return BANDS[-1]


def judge(metrics: dict, tokens: int) -> list[dict]:
    """按档位基准逐项算达标率。返回 [{metric, baseline, measured, pct, pass}]"""
    band_id, _upper, p50_base, p95_base, rate_base, rate_pct = band_of(tokens)
    out: list[dict] = []
    if p50_base:
        m = metrics.get("ttft_ms", {}).get("p50")
        if m:
            r = p50_base / (m / 1000.0) * 100.0
            out.append({"band": band_id, "metric": "P50 TTFT", "baseline_s": p50_base,
                        "measured_s": round(m / 1000.0, 3), "pct": round(r, 2),
                        "pass": r >= PASS_RATIO})
    if p95_base:
        m = metrics.get("ttft_ms", {}).get("p95")
        if m:
            r = p95_base / (m / 1000.0) * 100.0
            out.append({"band": band_id, "metric": "P95 TTFT", "baseline_s": p95_base,
                        "measured_s": round(m / 1000.0, 3), "pct": round(r, 2),
                        "pass": r >= PASS_RATIO})
    if rate_base and rate_pct:
        m = metrics.get("decode_tps", {}).get(rate_pct)
        if m:
            r = m / rate_base * 100.0
            out.append({"band": band_id, "metric": "%s Rate" % rate_pct.upper(),
                        "baseline_tps": rate_base, "measured_tps": round(m, 2),
                        "pct": round(r, 2), "pass": r >= PASS_RATIO})
    return out


# --------------------------------------------------------------------------- 组合执行
def run_combo(cfg: dict, tier: str, concurrency: int, filler_lines: int, log,
              salt: int = 0) -> dict:
    tokens = TIERS[tier]
    samples = max(cfg["min_samples"], concurrency)
    waves = -(-samples // concurrency)
    log("=== 组合 %s × 并发 %d：样本 %d，%d 波，输入约 %d token ==="
        % (tier, concurrency, samples, waves, tokens))
    recs: list[dict] = []
    lock = threading.Lock()
    started = time.strftime("%Y-%m-%dT%H:%M:%S")
    zero_waves = 0
    aborted = ""

    for wave in range(1, waves + 1):
        first = (wave - 1) * concurrency + 1
        batch = list(range(first, min(first + concurrency, samples + 1)))
        results: dict[int, dict] = {}

        def work(i: int) -> None:
            r = one_request(cfg, i, filler_lines, salt)
            with lock:
                results[i] = r

        threads = [threading.Thread(target=work, args=(i,), daemon=True) for i in batch]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        ok = 0
        for i in batch:
            r = results.get(i) or {"idx": i, "error": "线程无返回"}
            r["wave"] = wave
            r["combo"] = "%s:%d" % (tier, concurrency)
            recs.append(r)
            if r.get("ttft_ms"):
                ok += 1
        wave_recs = recs[-len(batch):]
        log("  波 %d/%d 完成：%d/%d 成功，最慢 %.1f s，限流 %d 条"
            % (wave, waves, ok, len(batch),
               max((r.get("total_ms") or 0) for r in wave_recs) / 1000.0,
               sum(1 for r in wave_recs if r.get("throttled"))))
        zero_waves = zero_waves + 1 if ok == 0 else 0
        if zero_waves >= 2 and wave < waves:
            aborted = "上游持续限流（连续 %d 波零成功），第 %d 波起中止" % (zero_waves, wave + 1)
            log("  ！%s" % aborted)
            break

    good = [r for r in recs if r.get("ttft_ms")]
    # 解码速率剔除退化样本：不到 150ms 的解码窗口会把 t/s 放大成天文数字
    rates = [r for r in good if r.get("decode_tps")
             and (r.get("decode_ms") or 0) >= 150 and (r.get("completion_tokens") or 0) >= 4]
    metrics = {
        "ttft_ms": stat_block([r["ttft_ms"] for r in good]),
        "ttft_content_ms": stat_block([r["ttft_content_ms"] for r in good if r["ttft_content_ms"]]),
        "total_ms": stat_block([r["total_ms"] for r in good]),
        "decode_tps": stat_block([r["decode_tps"] for r in rates]),
        "e2e_tps": stat_block([r["e2e_tps"] for r in rates]),
        "prompt_tokens": stat_block([r["prompt_tokens"] for r in good if r["prompt_tokens"]]),
        "completion_tokens": stat_block([r["completion_tokens"] for r in good
                                         if r["completion_tokens"]]),
        "rate_samples_used": len(rates),
        "rate_samples_dropped": sum(1 for r in good if r.get("decode_tps")) - len(rates),
    }
    fails = [r for r in recs if not r.get("ttft_ms")]
    combo = {
        "combo": "%s:%d" % (tier, concurrency),
        "tier": tier,
        "target_tokens": tokens,
        "concurrency": concurrency,
        "samples": samples,
        "waves": waves,
        "waves_done": wave,
        "started_at": started,
        "finished_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "requests": len(recs),
        "ok": len(good),
        "failed": len(fails),
        "throttled_rounds": sum(1 for r in recs if r.get("throttled")),
        "cache_hit_rounds": sum(1 for r in good if (r.get("cached_tokens") or 0) > 0),
        "aborted": aborted,
        "metrics": metrics,
        "judgement": judge(metrics, tokens),
        "failures": [{"idx": r.get("idx"), "http": r.get("http"), "error": r.get("error")}
                     for r in fails][:20],
        "rounds": recs,
    }
    if not good:
        log("  ！本组合零成功，无法判定")
    for j in combo["judgement"]:
        log("  %-10s 基准 %.2f%s / 实测 %.2f%s = %.2f%% %s"
            % (j["metric"],
               j.get("baseline_s", j.get("baseline_tps") or 0),
               "s" if "baseline_s" in j else " t/s",
               j.get("measured_s", j.get("measured_tps") or 0),
               "s" if "measured_s" in j else " t/s",
               j["pct"], "OK" if j["pass"] else "不达标"))
    return combo


# --------------------------------------------------------------------------- 自检
def self_test() -> int:
    checks: list[tuple[str, bool, str]] = []

    def ck(name: str, cond: bool, detail: str = "") -> None:
        checks.append((name, bool(cond), detail))

    s = pct([10, 20, 30, 40, 50], 0.5)
    ck("p50 线性插值", s == 30, str(s))
    ck("p95 上界", abs(pct([10, 20, 30, 40, 50], 0.95) - 48) < 1e-9, str(pct([10, 20, 30, 40, 50], 0.95)))
    ck("p5 下界", abs(pct([10, 20, 30, 40, 50], 0.05) - 12) < 1e-9)
    ck("空集合返回 None", pct([], 0.5) is None)

    ck("档位映射 128k", TIERS["128k"] == 131072)
    ck("档位映射 512k", TIERS["512k"] == 524288)
    ck("带选择 ≤128K", band_of(1024)[0] == "A_<=128K")
    ck("带选择 128k 边界仍在 A", band_of(131072)[0] == "A_<=128K")
    ck("带选择 200k 归 B", band_of(204800)[0] == "B_128K-200K")
    ck("带选择 512k 归 C", band_of(524288)[0] == "C_200K-1M")

    # 判定口径：周报 "基准 1.05 / 实测 1.58 = 66.43%"
    j = judge({"ttft_ms": {"p50": 1580.0, "p95": 1820.0}}, 131072)
    p50 = next(x for x in j if x["metric"] == "P50 TTFT")
    ck("TTFT 比例口径 = 基准/实测", abs(p50["pct"] - 66.46) < 0.1, str(p50["pct"]))
    ck("TTFT 66% 判不达标", p50["pass"] is False)
    # Strategy: ≤128K 带没有 Rate 基准
    ck("A 带不出 Rate 项", all("Rate" not in x["metric"] for x in j))

    j2 = judge({"ttft_ms": {"p50": 1750.0}, "decode_tps": {"p50": 223.38}}, 204800)
    rate = next(x for x in j2 if "Rate" in x["metric"])
    ck("Rate 比例口径 = 实测/基准", abs(rate["pct"] - 89.28) < 0.1, str(rate["pct"]))
    ck("Rate 89% 判不达标", rate["pass"] is False)

    j3 = judge({"ttft_ms": {"p50": 2090.0}, "decode_tps": {"p5": 101.53}}, 524288)
    r5 = next(x for x in j3 if x["metric"] == "P5 Rate")
    ck("C 带用 P5 Rate", abs(r5["pct"] - 53.81) < 0.1, str(r5["pct"]))

    ck("预设 16 组", len(PRESET_SLA16) == 16 and len(set(PRESET_SLA16)) == 16)
    ck("预设组合可解析", all(len(c.split(":")) == 2 and c.split(":")[0] in TIERS
                            for c in PRESET_SLA16))

    f1 = build_filler(random.Random(1), 30, "aaaa1111")
    f2 = build_filler(random.Random(2), 30, "bbbb2222")
    ck("填充无跨轮公共前缀", len(os.path.commonprefix([f1, f2])) < 12)
    # 同档位不同并发必须用不同 salt，否则会互相命中前缀缓存
    def seed_of(salt: int, idx: int) -> int:
        return 0xA50000 + salt * 100003 + idx * 7919

    g1 = build_filler(random.Random(seed_of(1, 1)), 30, "%08x" % (seed_of(1, 1) & 0xFFFFFFFF))
    g2 = build_filler(random.Random(seed_of(2, 1)), 30, "%08x" % (seed_of(2, 1) & 0xFFFFFFFF))
    ck("salt 区分不同组合", len(os.path.commonprefix([g1, g2])) < 12)
    ck("同 salt 同 idx 可复现", build_filler(random.Random(seed_of(1, 1)), 30, "x")
       == build_filler(random.Random(seed_of(1, 1)), 30, "x"))
    ck("占位 Key 拼接", _pin("sk-abc", 751) == "sk-abc-751")
    ck("占位 Key 幂等", _pin("sk-abc-751", 751) == "sk-abc-751")

    sse = [
        b'data: {"choices":[{"delta":{"role":"assistant"}}]}',
        b'data: {"choices":[{"delta":{"reasoning_content":"think"}}]}',
        b'data: {"choices":[{"delta":{"content":"ROUND-"}}]}',
        b'data: {"choices":[{"delta":{"content":"1 OK"},"finish_reason":"stop"}]}',
        b'data: {"choices":[],"usage":{"prompt_tokens":131072,"completion_tokens":9,'
        b'"prompt_tokens_details":{"cached_tokens":0}}}',
        b"data: [DONE]",
    ]
    st = parse_sse(sse, time.perf_counter())
    ck("首事件有值", st.t_first is not None)
    ck("首正文晚于首事件", st.t_first_content is None or st.t_first_content >= st.t_first)
    ck("正文拼接", st.text == "ROUND-1 OK", st.text)
    ck("usage 取到", st.usage.get("prompt_tokens") == 131072)
    ck("finish 取到", st.finish == "stop")
    ck("chunk 计数=3", st.chunks == 3, str(st.chunks))

    width = max(len(n) for n, _, _ in checks)
    bad = 0
    for name, ok, detail in checks:
        print("  [%s] %-*s %s" % ("OK" if ok else "FAIL", width, name, detail))
        bad += 0 if ok else 1
    print("自检 %d 项，失败 %d 项" % (len(checks), bad))
    return 0 if bad == 0 else 1


# --------------------------------------------------------------------------- 主流程
def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="SLA 档位矩阵压测（TTFT / 解码速率）")
    ap.add_argument("--url", default="")
    ap.add_argument("--model", required=False, default="deepseek-v4.1-flash-1214")
    ap.add_argument("--site", default="cn")
    ap.add_argument("--pin-channel", type=int, default=0)
    ap.add_argument("--combo", action="append", default=[],
                    help="档位:并发，如 64k:32，可重复")
    ap.add_argument("--preset", choices=("sla16",), default="")
    ap.add_argument("--min-samples", type=int, default=12,
                    help="每个组合最少样本数（并发更高时取并发数）")
    ap.add_argument("--max-tokens", type=int, default=512, help="输出上限（测解码速率用）")
    ap.add_argument("--reasoning-effort", default="", help="留空则不传")
    ap.add_argument("--timeout", type=float, default=600.0)
    ap.add_argument("--retry-429", type=int, default=3,
                    help="遇到上游 429 的重试次数（指数退避），0 表示不重试")
    ap.add_argument("--retry-wait", type=float, default=15.0, help="首次重试等待秒数，逐次翻倍")
    ap.add_argument("--cooldown", type=float, default=20.0, help="组合之间的冷却秒数")
    ap.add_argument("--out", default="")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--self-test", action="store_true")
    args = ap.parse_args(argv)

    if args.self_test:
        return self_test()

    combos_raw = list(args.combo)
    if args.preset == "sla16":
        combos_raw = list(PRESET_SLA16) + combos_raw
    if not combos_raw:
        ap.error("至少给一个 --combo 档位:并发，或用 --preset sla16")

    combos: list[tuple[str, int]] = []
    for c in combos_raw:
        tier, _, conc = c.partition(":")
        if tier not in TIERS:
            ap.error("未知档位 %r，可选 %s" % (tier, "/".join(TIERS)))
        conc = int(conc or 1)
        if conc < 1:
            ap.error("并发必须 ≥1")
        combos.append((tier, conc))

    if args.dry_run:
        total_req = 0
        total_tok = 0
        print("计划：模型 %s　站点 %s　渠道 %s　组合 %d 个"
              % (args.model, args.site, args.pin_channel or "-", len(combos)))
        print("%-10s %-4s %-6s %-5s %-10s %-8s" % ("档位", "并发", "样本", "波数", "输入token", "组内token"))
        for tier, conc in combos:
            samples = max(args.min_samples, conc)
            waves = -(-samples // conc)
            tok = TIERS[tier] * samples
            total_req += samples
            total_tok += tok
            print("%-10s %-4d %-6d %-5d %-10d %-8.2fM" % (tier, conc, samples, waves,
                                                          TIERS[tier], tok / 1e6))
        print("-" * 60)
        # 波次级时长估算：预热填充 + 解码 512 token + 并发争用惩罚
        prefill = {"1k": 0.4, "9k": 0.7, "16k": 0.8, "32k": 1.0, "64k": 1.2,
                   "128k": 1.5, "200k": 1.9, "512k": 2.6}
        decode_s = args.max_tokens / 180.0
        seconds = 0.0
        for tier, conc in combos:
            samples = max(args.min_samples, conc)
            waves = -(-samples // conc)
            seconds += waves * (prefill[tier] + decode_s) * (1.0 + conc / 40.0)
        print("合计请求 %d 次（含 1 次标定），输入约 %.1fM token，输出上限 %d token/次"
              % (total_req + 1, total_tok / 1e6, args.max_tokens))
        print("时长估算：理想约 %.0f 分钟；网关排队/上游限流下可能到 %.0f 分钟"
              % (seconds / 60.0, seconds / 60.0 * 2.5))
        return 0

    url = args.url or ""
    if not url:
        from site_creds import base_url
        url = base_url(args.site) + "/v1"
    cfg = {
        "url": url, "model": args.model, "key": "", "timeout": args.timeout,
        "max_tokens": args.max_tokens, "reasoning_effort": args.reasoning_effort or "",
        "min_samples": args.min_samples, "retry_429": args.retry_429,
        "retry_wait": args.retry_wait,
    }
    cfg["key"] = (pinned_key_for_channel(args.pin_channel, args.site)
                  if args.pin_channel else (resolve_token(args.site) or ""))
    if not cfg["key"]:
        raise SystemExit("未取到令牌：加 --pin-channel 或配置站点令牌环境变量")

    log = lambda m: print("[%s] %s" % (time.strftime("%H:%M:%S"), m), flush=True)  # noqa: E731

    started = time.strftime("%Y-%m-%dT%H:%M:%S")
    max_tier = max(TIERS[t] for t, _ in combos)
    filler_lines, per_line = calibrate(cfg, max_tier, log)
    results = []
    for serial, (tier, conc) in enumerate(combos):
        if serial and args.cooldown > 0:
            log("冷却 %.0fs 后进入下一组" % args.cooldown)
            time.sleep(args.cooldown)
        lines = max(int(round((TIERS[tier] - 40) / per_line)), 1)
        # salt 取自组合名本身（与执行顺序、分几次调用无关），保证任何两组之间的填充文本
        # 既不会完全相同、也不会互为前缀 —— 否则短档位的文本会成为长档位请求的公共前缀，
        # 触发上游前缀缓存，把 TTFT 测成偏乐观值。
        salt = int(hashlib.sha256(("%s|%d" % (tier, conc)).encode()).hexdigest()[:8], 16)
        results.append(run_combo(cfg, tier, conc, lines, log, salt=salt))

    # 汇总
    print("\n================ SLA 汇总（达标线 90%） ================")
    print("%-10s %-6s %-6s %-6s %-8s %s" % ("组合", "请求", "成功", "限流重试", "缓存命中", "判定"))
    fails = 0
    for r in results:
        verdict = []
        for j in r["judgement"]:
            verdict.append("%s %.1f%%%s" % (j["metric"], j["pct"], "" if j["pass"] else " ✗"))
        bad = [j for j in r["judgement"] if not j["pass"]]
        fails += len(bad)
        note = "；".join(verdict) or "无数据"
        if r.get("aborted"):
            note += "（中止：%s）" % r["aborted"]
        print("%-10s %-6d %-6d %-6d %-8d %s"
              % (r["combo"], r["requests"], r["ok"], r["throttled_rounds"],
                 r["cache_hit_rounds"], note))
    print("-" * 60)
    print("不达标项 %d 个 / 组合 %d 个" % (fails, len(results)))

    out = pathlib.Path(args.out) if args.out else (
        pathlib.Path(__file__).resolve().parents[1] / "reports" / time.strftime("%Y-%m")
        / ("%s_sla_matrix.json" % (args.pin_channel or "bench")))
    out.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "meta": {
            "gateway": url, "model": args.model, "site": args.site,
            "pin_channel": args.pin_channel or None, "preset": args.preset or None,
            "min_samples": args.min_samples, "max_tokens": args.max_tokens,
            "retry_429": args.retry_429, "retry_wait": args.retry_wait,
            "cooldown": args.cooldown,
            "pass_ratio": PASS_RATIO, "bands": [list(b) for b in BANDS],
            "started_at": started, "finished_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
        },
        "combos": results,
        "summary": {
            "combos": len(results),
            "requests": sum(r["requests"] for r in results),
            "ok": sum(r["ok"] for r in results),
            "failed": sum(r["failed"] for r in results),
            "throttled_rounds": sum(r["throttled_rounds"] for r in results),
            "fail_items": fails,
        },
    }
    out.write_text(json.dumps(payload, ensure_ascii=False, indent=1), encoding="utf-8")
    print("\n证据已写入：%s" % out)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
