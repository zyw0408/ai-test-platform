# -*- coding: utf-8 -*-
r"""双渠道/双模型「体感速度」对照基准（只量速度，不测兼容性）。

用途
----
同一网关、同一提示词、两档负载，交替轮询两个渠道，量三件事：
  TTFT      —— 发起请求到第一个 SSE data 事件（含 reasoning 增量）的毫秒数；
  解码速度   —— 首个事件到最后一个增量之间的 completion_tokens/秒（纯生成速度）；
  总耗时     —— 发起请求到流结束，用户实际等待时长。
2 档负载（--tiers）：
  short  短问答，max_tokens=200        —— 对应「普通聊天 / 轻量问答」
  code   长代码输出，max_tokens=1500  —— 对应「重度写代码 / Agent 多轮长输出」

设计要点
--------
1. **交替轮询**：round 外层、渠道内层，时间漂移对两边影响一致，避免「先跑的快」。
2. **缓存穿透**：每轮 system 段带随机 tag（--no-cache-bust 可关），两个渠道都拿不到上一轮前缀，
   避免缓存命中差异伪装成速度差异。
3. **不判兼容性**：只记 http / finish / usage，任何非 200 或异常都原样落进记录，不做断言。

用法
----
    # 干跑看计划（不联网）
    python scripts/bench_speed_ab.py --target 542:deepseek-v4.1-flash \
        --target 543:deepseek-v4.1-flash-1214 --dry-run

    # 正式跑：两档 × 3 轮 + 每渠道 1 次预热
    python scripts/bench_speed_ab.py --target 542:deepseek-v4.1-flash \
        --target 543:deepseek-v4.1-flash-1214 --tiers short code --rounds 3 \
        --out reports/2026-12/bench_speed_542_vs_543.json

    # 离线自检（不联网、不需要凭据）
    python scripts/bench_speed_ab.py --self-test

凭据：--target 用站点令牌拼 Pin（<TOKEN>-<渠道号>），从 site_creds 解析
（PINDU_CN_TOKEN / PINDU_CN_PAT，环境变量或 .secrets/sites.env）。任何 Key 都不打印、不落盘。
"""
from __future__ import annotations

import argparse
import json
import os
import pathlib
import random
import statistics
import sys
import time
import urllib.error
import urllib.request

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

DEFAULT_SITE = "cn"
DEFAULT_URL = None  # 由 site_creds.base_url(site) + /v1 推导

SCENARIOS = {
    "short": {
        "max_tokens": 200,
        "warm": "你是简洁的技术助手，回答控制在两三句话内。",
        "prompt": "用两三句话说清楚 HTTP/2 的多路复用解决了 HTTP/1.1 的什么问题。",
    },
    "code": {
        "max_tokens": 1500,
        "warm": "你是资深 Python 工程师，产出可直接落库的完整实现，不做占位省略。",
        "prompt": (
            "用 Python 3.11 实现一个线程安全的令牌桶限流器模块，要求：\n"
            "1) 类 TokenBucket，支持 capacity、refill_rate（每秒补充令牌数）、initial_tokens；\n"
            "2) 方法 acquire(n=1, timeout=None) 阻塞式获取，返回 bool；try_acquire(n=1) 非阻塞；\n"
            "3) 内部使用 monotonic 时钟，支持多线程并发调用；\n"
            "4) 完整类型注解与 docstring；\n"
            "5) 末尾给出 3 个 pytest 用例，覆盖限流、补桶、超时三种情形。\n"
            "请直接输出完整代码与说明，不要省略任何实现细节。"
        ),
    },
}


# --------------------------------------------------------------------------- 凭据
def _pin(raw: str, channel: int) -> str:
    """把 <token> 或 <token>-<数字> 归一成 <token>-<channel>（幂等）。"""
    head = raw.strip()
    tail = head.rsplit("-", 1)
    if len(tail) == 2 and tail[1].isdigit():
        head = tail[0]
    return "%s-%d" % (head, channel)


def pinned_key_for_channel(channel: int, site: str = DEFAULT_SITE) -> str:
    from site_creds import normalize_site, resolve  # 延迟导入，保证 --self-test 不依赖凭据

    key = normalize_site(site)
    raw = resolve(key, "token") or resolve(key, "pat")
    if not raw:
        raise SystemExit("未配置站点令牌 PINDU_%s_TOKEN（环境变量或 .secrets/sites.env）"
                         % key.upper())
    return _pin(raw, channel)


# --------------------------------------------------------------------------- SSE
def parse_stream(lines, clock=time.perf_counter):
    """逐行解析 SSE，返回时间戳（毫秒，相对 t0 由调用方折算）、usage、文本长度、finish。"""
    st = {
        "first_event_ts": None,      # 首个 data 事件
        "first_content_ts": None,    # 首个非空正文增量
        "last_delta_ts": None,       # 最后一个增量（正文或 reasoning）
        "usage": {},
        "finish": None,
        "content_chars": 0,
        "events": 0,
    }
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
        now = clock()
        st["events"] += 1
        if st["first_event_ts"] is None:
            st["first_event_ts"] = now
        if obj.get("usage"):
            st["usage"] = obj["usage"]
        for ch in obj.get("choices") or []:
            if not isinstance(ch, dict):
                continue
            if ch.get("finish_reason"):
                st["finish"] = ch["finish_reason"]
            delta = ch.get("delta") or {}
            touched = False
            ct = delta.get("content")
            if ct:
                st["content_chars"] += len(ct)
                touched = True
                if st["first_content_ts"] is None:
                    st["first_content_ts"] = now
            if delta.get("reasoning_content"):
                touched = True
            if touched:
                st["last_delta_ts"] = now
    return st


# --------------------------------------------------------------------------- 单轮
def build_body(model: str, scenario: str, round_no: int, cache_bust: bool,
               max_tokens: int | None = None) -> dict:
    sc = SCENARIOS[scenario]
    system = sc["warm"]
    if cache_bust:
        system = "[trace %08x] %s" % (random.getrandbits(32), system)
    return {
        "model": model,
        "messages": [
            {"role": "system", "content": system},
            {"role": "user", "content": sc["prompt"]},
        ],
        "max_tokens": max_tokens or sc["max_tokens"],
        "stream": True,
        "stream_options": {"include_usage": True},
    }


def run_round(cfg: dict, target: dict, scenario: str, round_no: int, kind: str = "round") -> dict:
    body = build_body(target["model"], scenario, round_no, cfg["cache_bust"],
                      cfg.get("max_tokens_override"))
    url = cfg["url"].rstrip("/") + "/chat/completions"
    req = urllib.request.Request(
        url,
        data=json.dumps(body, ensure_ascii=False).encode("utf-8"),
        headers={
            "Authorization": "Bearer " + target["key"],
            "Content-Type": "application/json",
            "Accept": "text/event-stream",
        },
        method="POST",
    )
    rec = {
        "channel": target["channel"], "model": target["model"], "scenario": scenario,
        "kind": kind, "round": round_no, "http": None,
        "ttft_ms": None, "ttft_content_ms": None, "total_ms": None,
        "completion_tokens": None, "reasoning_tokens": None, "prompt_tokens": None,
        "cached_tokens": None, "finish": None, "content_chars": 0,
        "decode_ms": None, "decode_tps": None, "e2e_tps": None,
        "request_id": None, "error": None,
    }
    t0 = time.perf_counter()
    try:
        with urllib.request.urlopen(req, timeout=cfg["timeout"]) as resp:
            rec["http"] = resp.status
            rec["request_id"] = (resp.headers.get("x-oneapi-request-id")
                                 or resp.headers.get("x-request-id")
                                 or resp.headers.get("request-id"))
            st = parse_stream(resp)
        t_end = time.perf_counter()
        rec["total_ms"] = round((t_end - t0) * 1000.0, 1)

        def rel(ts):
            return None if ts is None else round((ts - t0) * 1000.0, 1)

        rec["ttft_ms"] = rel(st["first_event_ts"])
        rec["ttft_content_ms"] = rel(st["first_content_ts"])
        rec["finish"] = st["finish"]
        rec["content_chars"] = st["content_chars"]

        u = st["usage"] or {}
        det = u.get("prompt_tokens_details") or {}
        rec["prompt_tokens"] = u.get("prompt_tokens")
        rec["completion_tokens"] = u.get("completion_tokens")
        rec["reasoning_tokens"] = (u.get("completion_tokens_details") or {}).get("reasoning_tokens")
        rec["cached_tokens"] = det.get("cached_tokens", u.get("cached_tokens"))

        if st["first_event_ts"] is not None and st["last_delta_ts"] is not None:
            window = (st["last_delta_ts"] - st["first_event_ts"]) * 1000.0
            rec["decode_ms"] = round(window, 1)
            ctok = rec["completion_tokens"]
            if ctok and window > 0:
                rec["decode_tps"] = round(max(ctok - 1, 0) / (window / 1000.0), 2)
        if rec["completion_tokens"] and rec["total_ms"]:
            rec["e2e_tps"] = round(rec["completion_tokens"] / (rec["total_ms"] / 1000.0), 2)
        if rec["ttft_ms"] is None:
            rec["error"] = "无 SSE data 事件"
    except urllib.error.HTTPError as exc:
        rec["total_ms"] = round((time.perf_counter() - t0) * 1000.0, 1)
        rec["http"] = exc.code
        rec["error"] = "HTTP %s %s" % (exc.code, exc.read().decode("utf-8", "replace")[:300])
    except Exception as exc:  # noqa: BLE001 - 网络层任何异常都要落进记录
        rec["total_ms"] = round((time.perf_counter() - t0) * 1000.0, 1)
        rec["error"] = "%s: %s" % (type(exc).__name__, str(exc)[:200])
    return rec


# --------------------------------------------------------------------------- 汇总
def agg(values):
    vals = [v for v in values if isinstance(v, (int, float))]
    if not vals:
        return None
    vals_sorted = sorted(vals)
    return {
        "n": len(vals),
        "median": round(statistics.median(vals), 2),
        "mean": round(statistics.fmean(vals), 2),
        "min": round(vals_sorted[0], 2),
        "max": round(vals_sorted[-1], 2),
    }


def summarize(recs: list[dict], targets: list[dict], tiers: list[str]) -> dict:
    out = {}
    for t in targets:
        label = "%s:%s" % (t["channel"], t["model"])
        out[label] = {}
        for tier in tiers:
            rows = [r for r in recs
                    if r["channel"] == t["channel"] and r["scenario"] == tier
                    and r["kind"] == "round"]
            out[label][tier] = {
                "rounds": len(rows),
                "ok": sum(1 for r in rows if r["error"] is None),
                "ttft_ms": agg([r["ttft_ms"] for r in rows]),
                "ttft_content_ms": agg([r["ttft_content_ms"] for r in rows]),
                "decode_tps": agg([r["decode_tps"] for r in rows]),
                "e2e_tps": agg([r["e2e_tps"] for r in rows]),
                "total_ms": agg([r["total_ms"] for r in rows]),
                "completion_tokens": agg([r["completion_tokens"] for r in rows]),
                "reasoning_tokens": agg([r["reasoning_tokens"] for r in rows]),
            }
    return out


def compare(summary: dict, targets: list[dict], tiers: list[str]) -> dict:
    """两个目标时给出 B 相对 A 的百分比差（正=更慢/更高）。"""
    if len(targets) != 2:
        return {}
    a = "%s:%s" % (targets[0]["channel"], targets[0]["model"])
    b = "%s:%s" % (targets[1]["channel"], targets[1]["model"])
    out = {"baseline": a, "candidate": b, "delta_pct": {}}
    for tier in tiers:
        cell = {}
        for metric in ("ttft_ms", "decode_tps", "total_ms", "completion_tokens"):
            va = (summary.get(a, {}).get(tier, {}).get(metric) or {}).get("median")
            vb = (summary.get(b, {}).get(tier, {}).get(metric) or {}).get("median")
            if va and vb:
                cell[metric] = round((vb - va) / va * 100.0, 1)
        out["delta_pct"][tier] = cell
    return out


# --------------------------------------------------------------------------- 主流程
def parse_targets(pairs: list[str]) -> list[dict]:
    targets = []
    for raw in pairs:
        if ":" not in raw:
            raise SystemExit("--target 格式为 <渠道号>:<模型名>，收到 %r" % raw)
        ch_s, model = raw.split(":", 1)
        targets.append({"channel": int(ch_s), "model": model.strip()})
    return targets


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="双渠道体感速度对照（TTFT / 解码速度 / 总耗时）")
    ap.add_argument("--target", action="append", required=False, default=None,
                    help="<渠道号>:<模型名>，可重复，最多 2 个")
    ap.add_argument("--site", default=DEFAULT_SITE, help="cn / global / video，默认 cn")
    ap.add_argument("--url", default=DEFAULT_URL, help="网关根地址，默认取站点 base_url + /v1")
    ap.add_argument("--tiers", nargs="+", choices=list(SCENARIOS), default=["short", "code"])
    ap.add_argument("--rounds", type=int, default=3, help="每档每渠道正式轮数，默认 3")
    ap.add_argument("--max-tokens", type=int, default=None,
                    help="覆盖档位默认 max_tokens（放在思考/正文能自然收尾的预算上，默认按档位）")
    ap.add_argument("--warmup", type=int, default=1, help="每档每渠道预热次数（不计入统计）")
    ap.add_argument("--timeout", type=float, default=300.0)
    ap.add_argument("--no-cache-bust", action="store_true", help="关闭每轮随机前缀")
    ap.add_argument("--out", default=None)
    ap.add_argument("--dry-run", action="store_true", help="只打印计划，不发请求")
    ap.add_argument("--self-test", action="store_true", help="离线自检")
    args = ap.parse_args(argv)

    if args.self_test:
        return self_test()

    targets = parse_targets(args.target or [])
    if not targets:
        raise SystemExit("至少一个 --target <渠道号>:<模型名>")
    if len(targets) > 2:
        raise SystemExit("最多 2 个 --target（对照专用）")

    site_base = None
    if not args.url:
        from site_creds import base_url

        site_base = base_url(args.site).rstrip("/")
        url = site_base + "/v1"
    else:
        url = args.url

    cfg = {
        "url": url,
        "timeout": args.timeout,
        "cache_bust": not args.no_cache_bust,
        "max_tokens_override": args.max_tokens,
    }
    plan = {"targets": ["%s:%s" % (t["channel"], t["model"]) for t in targets],
            "tiers": args.tiers, "rounds": args.rounds, "warmup": args.warmup,
            "url": url, "cache_bust": cfg["cache_bust"],
            "max_tokens": {t: (args.max_tokens or SCENARIOS[t]["max_tokens"]) for t in args.tiers}}
    if args.dry_run:
        print(json.dumps(plan, ensure_ascii=False, indent=1))
        for tier in args.tiers:
            print("  %-6s max_tokens=%-5s requests=%d"
                  % (tier, plan["max_tokens"][tier],
                     (args.warmup + args.rounds) * len(targets)))
        return 0

    for t in targets:
        t["key"] = pinned_key_for_channel(t["channel"], args.site)
    print("网关 %s｜目标 %s｜档位 %s｜%d 轮 + %d 预热｜缓存穿透=%s"
          % (url, plan["targets"], args.tiers, args.rounds, args.warmup, cfg["cache_bust"]))

    started = time.strftime("%Y-%m-%d %H:%M:%S")
    recs = []
    for tier in args.tiers:
        for w in range(args.warmup):
            for t in targets:
                r = run_round(cfg, t, tier, 0, kind="warmup")
                recs.append(r)
                print("  预热 %-5s ch=%-4s http=%s ttft=%sms tok=%s %s"
                      % (tier, t["channel"], r["http"], r["ttft_ms"],
                         r["completion_tokens"], r["error"] or ""))
        for n in range(1, args.rounds + 1):
            for t in targets:
                r = run_round(cfg, t, tier, n, kind="round")
                recs.append(r)
                print("  轮%02d %-5s ch=%-4s http=%s ttft=%sms tps=%s total=%sms tok=%s %s"
                      % (n, tier, t["channel"], r["http"], r["ttft_ms"], r["decode_tps"],
                         r["total_ms"], r["completion_tokens"], r["error"] or ""))

    summary = summarize(recs, targets, args.tiers)
    cmp = compare(summary, targets, args.tiers)
    finished = time.strftime("%Y-%m-%d %H:%M:%S")

    print("\n==== 汇总（中位数） ====")
    for label, tiers in summary.items():
        for tier, cell in tiers.items():
            print("%-34s %-5s n=%d/%d  TTFT=%.0fms  解码=%.2f tok/s  e2e=%.2f tok/s  总耗时=%.0fms  输出=%.0f tok"
                  % (label, tier, cell["ok"], cell["rounds"],
                     (cell["ttft_ms"] or {}).get("median", -1),
                     (cell["decode_tps"] or {}).get("median", -1),
                     (cell["e2e_tps"] or {}).get("median", -1),
                     (cell["total_ms"] or {}).get("median", -1),
                     (cell["completion_tokens"] or {}).get("median", -1)))
    if cmp:
        print("\n==== 相对差（%s → %s，正=后者更慢） ====" % (cmp["baseline"], cmp["candidate"]))
        for tier, cell in cmp["delta_pct"].items():
            print("  %-5s TTFT %+.1f%%｜解码 %+.1f%%｜总耗时 %+.1f%%｜输出 token %+.1f%%"
                  % (tier, cell.get("ttft_ms", 0), cell.get("decode_tps", 0),
                     cell.get("total_ms", 0), cell.get("completion_tokens", 0)))

    out = pathlib.Path(args.out) if args.out else (
        pathlib.Path(__file__).resolve().parents[1] / "reports" / time.strftime("%Y-%m")
        / ("bench_speed_%s.json" % "_vs_".join(str(t["channel"]) for t in targets)))
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps({
        "meta": {"gateway": url, "targets": plan["targets"], "tiers": args.tiers,
                 "rounds": args.rounds, "warmup": args.warmup,
                 "cache_bust": cfg["cache_bust"], "started_at": started,
                 "finished_at": finished},
        "summary": summary, "compare": cmp,
        "rounds": recs,
    }, ensure_ascii=False, indent=1), encoding="utf-8")
    print("\n证据已写入：%s" % out)
    return 0 if all(r["error"] is None for r in recs if r["kind"] == "round") else 1


# --------------------------------------------------------------------------- 自检
def self_test() -> int:
    fails = []
    checked = []

    def chk(name, cond, detail=""):
        checked.append(name)
        print("%s %s%s" % ("PASS" if cond else "FAIL", name, ("" if cond else "  " + detail)))
        if not cond:
            fails.append(name)

    chk("关键词先剥后拼幂等", _pin("sk-abc-7", 542) == "sk-abc-542")
    chk("无后缀直接拼", _pin("sk-abc", 543) == "sk-abc-543")
    chk("中位数", agg([1, 2, 3, 4])["median"] == 2.5)
    chk("空样本返回None", agg([None, None]) is None)

    lines = [
        b"",
        b": keep-alive",
        b'data: {"choices":[{"delta":{"reasoning_content":"think"}}]}',
        b'data: {"choices":[{"delta":{"content":"he"}}]}',
        b'data: {"choices":[{"delta":{"content":"llo"},"finish_reason":"stop"}]}',
        b'data: {"usage":{"prompt_tokens":11,"completion_tokens":3,'
        b'"completion_tokens_details":{"reasoning_tokens":1},"prompt_tokens_details":{"cached_tokens":0}}}',
        b"data: [DONE]",
    ]
    ticks = iter([1.0, 1.2, 1.5, 1.8, 1.9, 2.0])
    st = parse_stream(lines, clock=lambda: next(ticks))
    chk("事件计数(跳过空行与注释)", st["events"] == 4, str(st["events"]))
    chk("首事件时间", st["first_event_ts"] == 1.0)
    chk("首正文时间", st["first_content_ts"] == 1.2, str(st["first_content_ts"]))
    chk("末增量时间", st["last_delta_ts"] == 1.5, str(st["last_delta_ts"]))
    chk("usage 取到", st["usage"].get("completion_tokens") == 3)
    chk("finish 取到", st["finish"] == "stop")
    chk("正文长度", st["content_chars"] == 5)

    body = build_body("m", "code", 1, cache_bust=True)
    chk("code 档 max_tokens", body["max_tokens"] == 1500)
    chk("缓存穿透带 trace", body["messages"][0]["content"].startswith("[trace "))
    body2 = build_body("m", "code", 1, cache_bust=False)
    chk("关闭穿透不带 trace", not body2["messages"][0]["content"].startswith("[trace "))
    chk("--max-tokens 覆盖生效", build_body("m", "code", 1, True, max_tokens=8000)["max_tokens"] == 8000)

    fake_targets = [{"channel": 542, "model": "a"}, {"channel": 543, "model": "b"}]
    recs = []
    for ch, tps, ttft in ((542, 80.0, 400.0), (543, 60.0, 600.0)):
        for i in range(2):
            recs.append({"channel": ch, "model": "m", "scenario": "short", "kind": "round",
                         "ttft_ms": ttft, "ttft_content_ms": ttft, "decode_tps": tps,
                         "e2e_tps": tps, "total_ms": 2000.0, "completion_tokens": 200,
                         "reasoning_tokens": 0, "error": None})
    sm = summarize(recs, fake_targets, ["short"])
    chk("汇总取到两目标", len(sm) == 2)
    cp = compare(sm, fake_targets, ["short"])["delta_pct"]["short"]
    chk("解码差计算 -25%", cp["decode_tps"] == -25.0, str(cp))
    chk("TTFT 差计算 +50%", cp["ttft_ms"] == 50.0, str(cp))

    print("\n自检：%d 项通过，%d 项失败" % (len(checked) - len(fails), len(fails)))
    return 0 if not fails else 1


if __name__ == "__main__":
    raise SystemExit(main())
