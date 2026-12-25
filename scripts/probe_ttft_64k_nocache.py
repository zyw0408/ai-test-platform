# -*- coding: utf-8 -*-
"""长输入 TTFT 探针：固定目标输入 token 数，可按「每轮全新前缀（无缓存）」或「共享前缀（打满缓存）」两种口径跑，可并发多轮。

用途
----
给推理模型（如 Kimi K3.1 Pro）量「64k 输入、无缓存」场景下的首字耗时分布：
  首事件 TTFT —— 从发起请求到收到第一个 SSE data 事件的耗时（含 reasoning 流首个增量）；
  首正文 TTFT —— 从发起请求到第一个非空正文 content 增量的耗时（用户真正看到字的时刻）。
两条都记，因为 reasoning 模型的首个事件通常只是 thinking，二者能差出数秒。

设计要点
--------
1. 前缀口径两种（--prefix-mode）：
   - unique：每轮填充文本由独立随机种子生成（首行再带随机 tag），轮间无公共前缀，cached_tokens 应为 0；
   - shared：所有轮共用同一份填充文本，先打 --warmup 次预热把缓存写进去，之后每轮的 cached_tokens
     应约等于输入规模 —— 用来量「命中缓存后首字还剩多少时间」。
   两种口径都记录 cached_tokens，命中/未命中在汇总里直接给出，不靠推断。
2. 目标 token 数靠一次极小标定请求（默认 200 行）反推每行 token 数，再线性放大到目标值，
   所以 --tokens 65536 是实测口径而不是估算。
3. 并发按「波」组织：--concurrency 5 --rounds 20 即 5 路 × 4 波，波内并发、波间串行。

用法
----
    # 干跑看计划
    python scripts/probe_ttft_64k_nocache.py --pin-channel 425 --dry-run

    # 实测：64k 输入、无前缀、5 路 × 4 波
    python scripts/probe_ttft_64k_nocache.py --pin-channel 425 \
        --url https://pinducloud.com.cn/v1 --model kimi-k3.1-pro \
        --tokens 65536 --rounds 20 --concurrency 5 \
        --out reports/2026-12/425_ttft_64k_nocache.json

    # 实测：64k 输入、共享前缀打满缓存（先 1 次预热写入）
    python scripts/probe_ttft_64k_nocache.py --pin-channel 425 \
        --tokens 65536 --rounds 20 --concurrency 5 --prefix-mode shared \
        --out reports/2026-12/425_ttft_64k_cached.json

    # 离线自检（不联网）
    python scripts/probe_ttft_64k_nocache.py --self-test

凭据：--pin-channel 时用站点令牌拼占位（<TOKEN>-<渠道号>），否则读环境变量
SUPPLIER_API_KEY / MODELSAI_API_KEY / API_COMPAT_KEY 或 Windows 注册表 HKCU\\Environment。
任何 Key 都不打印、不落盘。
"""
from __future__ import annotations

import argparse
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
DEFAULT_MODEL = "kimi-k3.1-pro"
SHARED_SEED = 0x5EED  # shared 口径下所有轮共用的填充种子


# --------------------------------------------------------------------------- 凭据
def _pin(raw: str, channel: int) -> str:
    """把 <token> 或 <token>-<数字> 归一成 <token>-<channel>（幂等）。"""
    head = raw.strip()
    tail = head.rsplit("-", 1)
    if len(tail) == 2 and tail[1].isdigit():
        head = tail[0]
    return "%s-%d" % (head, channel)


def pinned_key_for_channel(channel: int, site: str = "cn") -> str:
    from site_creds import normalize_site, resolve  # 工作区脚本，延迟导入避免自检时依赖

    key = normalize_site(site)
    raw = resolve(key, "token") or resolve(key, "pat")
    if not raw:
        raise SystemExit("未配置站点令牌 PINDU_%s_TOKEN（.secrets/sites.env 或环境变量）"
                         % key.upper())
    return _pin(raw, channel)


def key_from_env() -> str:
    for name in ("SUPPLIER_API_KEY", "MODELSAI_API_KEY", "API_COMPAT_KEY"):
        v = os.environ.get(name)
        if v:
            return v.strip()
    if os.name == "nt":
        try:
            import winreg

            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, "Environment") as k:
                for name in ("SUPPLIER_API_KEY", "MODELSAI_API_KEY", "API_COMPAT_KEY"):
                    try:
                        v, _ = winreg.QueryValueEx(k, name)
                    except OSError:
                        continue
                    if v:
                        return str(v).strip()
        except OSError:
            pass
    return ""


# --------------------------------------------------------------------------- 填充文本
def build_filler(rng: random.Random, lines: int, tag: str) -> str:
    """生成 lines 行随机词表文本，首行带唯一 tag，保证与其它轮无公共前缀。"""
    out = ["PREFIX-%s unique per round" % tag]
    for i in range(lines):
        out.append("%05d %s" % (i, " ".join(rng.choice(WORDS) for _ in range(10))))
    return "\n".join(out)


# --------------------------------------------------------------------------- SSE
class SseStats:
    __slots__ = ("ttft_event", "ttft_reasoning", "ttft_content", "usage", "text", "events", "finish")

    def __init__(self) -> None:
        self.ttft_event = None
        self.ttft_reasoning = None
        self.ttft_content = None
        self.usage = {}
        self.text = ""
        self.events = 0
        self.finish = None


def parse_sse_stats(lines, t0: float) -> SseStats:
    """逐行解析 SSE，记录首事件 / 首 reasoning / 首正文时间戳（毫秒，相对 t0）。"""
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
        if st.ttft_event is None:
            st.ttft_event = now
        if obj.get("usage"):
            st.usage = obj["usage"]
        for ch in obj.get("choices") or []:
            if not isinstance(ch, dict):
                continue
            if ch.get("finish_reason"):
                st.finish = ch["finish_reason"]
            delta = ch.get("delta") or {}
            rc = delta.get("reasoning_content")
            if rc and st.ttft_reasoning is None:
                st.ttft_reasoning = now
            ct = delta.get("content")
            if ct:
                st.text += ct
                if st.ttft_content is None:
                    st.ttft_content = now
    return st


# --------------------------------------------------------------------------- 单轮
def build_messages(cfg: dict, idx: int, filler_lines: int) -> tuple[list[dict], int]:
    """构造 messages：shared 口径下 system 段所有轮相同；--prefix-tokens 时 user 段额外补变化填充。"""
    seed = (cfg.get("shared_seed", SHARED_SEED) if cfg.get("prefix_mode") == "shared"
            else 0xA50000 + idx * 7919)
    rng = random.Random(seed)
    tag = "%08x" % (seed & 0xFFFFFFFF)
    filler = build_filler(rng, filler_lines, tag)
    task = TASK_TMPL.format(n=idx)
    if cfg.get("prefix_tokens"):
        v_seed = 0xB00000 + idx * 7919
        v_rng = random.Random(v_seed)
        var = build_filler(v_rng, cfg.get("variable_lines") or 1, "%08x" % (v_seed & 0xFFFFFFFF))
        user_content = var + "\n\n" + task
    else:
        user_content = task
    return [{"role": "system", "content": filler}, {"role": "user", "content": user_content}], seed


def one_round(cfg: dict, idx: int, filler_lines: int, seed: int) -> dict:
    messages, seed = build_messages(cfg, idx, filler_lines)
    tag = "%08x" % (seed & 0xFFFFFFFF)
    body = {
        "model": cfg["model"],
        "messages": messages,
        "max_completion_tokens": cfg["max_tokens"],
        "stream": True,
        "stream_options": {"include_usage": True},
    }
    if cfg["reasoning_effort"]:
        body["reasoning_effort"] = cfg["reasoning_effort"]
    if cfg["prompt_cache_off"]:
        body["prompt_cache_options"] = {"mode": "disabled"}

    url = cfg["url"].rstrip("/") + "/chat/completions"
    req = urllib.request.Request(
        url,
        data=json.dumps(body, ensure_ascii=False).encode("utf-8"),
        headers={
            "Authorization": "Bearer " + cfg["key"],
            "Content-Type": "application/json",
            "Accept": "text/event-stream",
        },
        method="POST",
    )
    rec = {"round": idx, "wave": (idx - 1) // cfg["concurrency"] + 1, "seed": seed, "tag": tag,
           "kind": "warmup" if idx == 0 else "round",
           "http": None, "ttft_event_ms": None, "ttft_reasoning_ms": None, "ttft_content_ms": None,
           "total_ms": None, "prompt_tokens": None, "cached_tokens": None, "cache_write_tokens": None,
           "completion_tokens": None,
           "reasoning_tokens": None, "finish": None, "text": "", "error": None,
           "request_id": None, "filler_lines": filler_lines}
    t0 = time.perf_counter()
    try:
        with urllib.request.urlopen(req, timeout=cfg["timeout"]) as resp:
            rec["http"] = resp.status
            rec["request_id"] = (resp.headers.get("x-oneapi-request-id")
                                 or resp.headers.get("x-request-id")
                                 or resp.headers.get("request-id"))
            st = parse_sse_stats(resp, t0)
        rec["total_ms"] = (time.perf_counter() - t0) * 1000.0
        rec["ttft_event_ms"] = st.ttft_event
        rec["ttft_reasoning_ms"] = st.ttft_reasoning
        rec["ttft_content_ms"] = st.ttft_content
        rec["text"] = st.text[:120]
        rec["finish"] = st.finish
        u = st.usage or {}
        det = u.get("prompt_tokens_details") or {}
        rec["prompt_tokens"] = u.get("prompt_tokens")
        rec["cached_tokens"] = det.get("cached_tokens", u.get("cached_tokens"))
        rec["cache_write_tokens"] = det.get("cache_write_tokens", u.get("cache_write_tokens"))
        rec["completion_tokens"] = u.get("completion_tokens")
        rec["reasoning_tokens"] = (u.get("completion_tokens_details") or {}).get("reasoning_tokens")
        if rec["ttft_event_ms"] is None:
            rec["error"] = "无 SSE data 事件"
    except urllib.error.HTTPError as exc:
        rec["total_ms"] = (time.perf_counter() - t0) * 1000.0
        rec["http"] = exc.code
        body_txt = exc.read().decode("utf-8", "replace")
        rec["error"] = "HTTP %s %s" % (exc.code, body_txt[:300])
    except Exception as exc:  # noqa: BLE001 - 网络层任何异常都要落进记录
        rec["total_ms"] = (time.perf_counter() - t0) * 1000.0
        rec["error"] = "%s: %s" % (type(exc).__name__, str(exc)[:200])
    return rec


# --------------------------------------------------------------------------- 标定
def calibrate(cfg: dict, target: int, log) -> tuple[int, int, float]:
    """用极小样本反推每行 token 数，算出命中目标的填充行数。返回 (行数, 实测 prompt_tokens, 每行 token)。"""
    probe_lines = 200
    rec = one_round({**cfg, "concurrency": 1, "prefix_tokens": 0}, 0, probe_lines, seed=0xC0FFEE)
    got = rec.get("prompt_tokens")
    if not got:
        raise SystemExit("标定请求失败，无法确定填充规模：%s" % (rec.get("error") or rec.get("http")))
    per_line = max((got - 40) / float(probe_lines), 1.0)  # 扣掉任务句与角色开销
    lines = max(int(round((target - 40) / per_line)), 1)
    log("标定：%d 行 → prompt_tokens=%d（约 %.2f token/行），故 %.0f 目标取 %d 行"
        % (probe_lines, got, per_line, target, lines))
    return lines, got, per_line


# --------------------------------------------------------------------------- 统计
def stats_of(vals: list[float]) -> dict:
    vals = [v for v in vals if isinstance(v, (int, float))]
    if not vals:
        return {}
    vals = sorted(vals)
    def pick(p: float) -> float:
        k = (len(vals) - 1) * p
        lo, hi = int(k), min(int(k) + 1, len(vals) - 1)
        return vals[lo] + (vals[hi] - vals[lo]) * (k - lo)
    return {"n": len(vals), "min": vals[0], "p50": statistics.median(vals),
            "p90": pick(0.9), "max": vals[-1], "mean": statistics.fmean(vals)}


def summarize(recs: list[dict]) -> dict:
    ok = [r for r in recs if r.get("ttft_event_ms") is not None]
    return {
        "requests": len(recs),
        "ok": len(ok),
        "failed": len(recs) - len(ok),
        "ttft_event_ms": stats_of([r.get("ttft_event_ms") for r in ok]),
        "ttft_reasoning_ms": stats_of([r.get("ttft_reasoning_ms") for r in ok]),
        "ttft_content_ms": stats_of([r.get("ttft_content_ms") for r in ok]),
        "total_ms": stats_of([r.get("total_ms") for r in ok]),
        "prompt_tokens": stats_of([r.get("prompt_tokens") for r in ok]),
        "cache_hits": sum(1 for r in ok if (r.get("cached_tokens") or 0) > 0),
        "cached_tokens": stats_of([r.get("cached_tokens") for r in ok
                                   if r.get("cached_tokens") is not None]),
    }


# --------------------------------------------------------------------------- 自检
def self_test() -> int:
    checks: list[tuple[str, bool, str]] = []

    def ck(name: str, cond: bool, detail: str = "") -> None:
        checks.append((name, bool(cond), detail))

    # 1) 填充文本：行数、唯一前缀、可复现
    f1 = build_filler(random.Random(1), 50, "aaaa1111")
    f2 = build_filler(random.Random(1), 50, "aaaa1111")
    f3 = build_filler(random.Random(2), 50, "bbbb2222")
    ck("填充行数=51（含 tag 行）", len(f1.splitlines()) == 51, str(len(f1.splitlines())))
    ck("同种子可复现", f1 == f2)
    ck("不同种子不同内容", f1 != f3)
    ck("首行带唯一 tag", f1.splitlines()[0].startswith("PREFIX-aaaa1111"))
    ck("公共前缀极短（无跨轮共享）", len(os.path.commonprefix([f1, f3])) < 12,
       str(len(os.path.commonprefix([f1, f3]))))

    # 1b) 前缀口径：shared 下所有轮共用同一份填充，unique 下不共享
    sh = [build_filler(random.Random(SHARED_SEED), 50, "%08x" % (SHARED_SEED & 0xFFFFFFFF))
          for _ in range(3)]
    ck("shared 轮间前缀完全一致", sh[0] == sh[1] == sh[2]
       and len(os.path.commonprefix(sh)) == len(sh[0]))
    un = build_filler(random.Random(0xA50007), 50, "%08x" % 0xA50007)
    ck("unique 轮间不共享前缀", len(os.path.commonprefix([sh[0], un])) < 12,
       str(len(os.path.commonprefix([sh[0], un]))))

    # 1c) --prefix-tokens 结构：system 段跨轮一致、user 段每轮不同
    pc = {"prefix_mode": "shared", "shared_seed": SHARED_SEED, "prefix_tokens": 100,
          "variable_lines": 7}
    m1, _ = build_messages(pc, 1, 20)
    m2, _ = build_messages(pc, 2, 20)
    ck("prefix 结构：system 跨轮一致", m1[0]["content"] == m2[0]["content"])
    ck("prefix 结构：user 每轮不同", m1[1]["content"] != m2[1]["content"])
    ck("prefix 结构：变化段行数正确", len(m1[1]["content"].splitlines()) == 7 + 1 + 1 + 1,
       str(len(m1[1]["content"].splitlines())))
    ck("prefix 结构：user 以任务句结尾", m1[1]["content"].endswith(TASK_TMPL.format(n=1)))
    base, _ = build_messages({"prefix_mode": "shared", "shared_seed": SHARED_SEED}, 1, 20)
    ck("无 prefix 时 user 只有任务句", base[1]["content"] == TASK_TMPL.format(n=1), base[1]["content"])

    # 2) 占位 Key 归一
    ck("占位 Key 拼接", _pin("sk-abc", 425) == "sk-abc-425")
    ck("占位 Key 幂等", _pin("sk-abc-425", 425) == "sk-abc-425")

    # 3) SSE 解析：首事件 / 首 reasoning / 首正文 / usage
    sse = [
        b'data: {"choices":[{"delta":{"role":"assistant"}}]}',
        b": keep-alive",
        b'data: {"choices":[{"delta":{"reasoning_content":"think"}}]}',
        b'data: {"choices":[{"delta":{"content":"ROUND-"}}]}',
        b'data: {"choices":[{"delta":{"content":"1 OK"},"finish_reason":"stop"}]}',
        b'data: {"choices":[],"usage":{"prompt_tokens":65000,"completion_tokens":9,'
        b'"prompt_tokens_details":{"cached_tokens":0}}}',
        b"data: [DONE]",
    ]
    st = parse_sse_stats(sse, time.perf_counter())
    ck("首事件时间戳有值", st.ttft_event is not None)
    ck("首 reasoning 早于首正文", st.ttft_reasoning is not None and st.ttft_content is not None
       and st.ttft_reasoning <= st.ttft_content)
    ck("正文拼接正确", st.text == "ROUND-1 OK", st.text)
    ck("usage 取到", st.usage.get("prompt_tokens") == 65000, str(st.usage)[:60])
    ck("finish_reason 取到", st.finish == "stop", str(st.finish))
    ck("注释行被跳过", st.events == 5, str(st.events))

    # 4) 统计口径
    s = stats_of([100, 200, 300, 400, 500])
    ck("p50 正确", s["p50"] == 300, str(s["p50"]))
    ck("min/max 正确", s["min"] == 100 and s["max"] == 500)
    ck("空集合返回空字典", stats_of([]) == {})

    # 5) 汇总：失败轮不影响统计
    recs = [
        {"ttft_event_ms": 100.0, "ttft_content_ms": 800.0, "total_ms": 2000.0, "prompt_tokens": 65000,
         "cached_tokens": 0},
        {"ttft_event_ms": None, "error": "HTTP 502"},
        {"ttft_event_ms": 300.0, "ttft_content_ms": 900.0, "total_ms": 2100.0, "prompt_tokens": 65000,
         "cached_tokens": 0},
    ]
    sm = summarize(recs)
    ck("失败轮单列", sm["ok"] == 2 and sm["failed"] == 1, str((sm["ok"], sm["failed"])))
    ck("TTFT 中位数", sm["ttft_event_ms"]["p50"] == 200.0, str(sm["ttft_event_ms"]["p50"]))
    ck("缓存命中计数", sm["cache_hits"] == 0)
    ck("缓存读取统计成字段", sm["cached_tokens"]["p50"] == 0, str(sm["cached_tokens"]))
    hit = summarize([{"ttft_event_ms": 100.0, "cached_tokens": 63906}])
    ck("命中轮计为 cache_hits", hit["cache_hits"] == 1 and hit["cached_tokens"]["p50"] == 63906)

    width = max(len(n) for n, _, _ in checks)
    bad = 0
    for name, ok, detail in checks:
        print("  [%s] %-*s %s" % ("OK" if ok else "FAIL", width, name, detail))
        bad += 0 if ok else 1
    print("自检 %d 项，失败 %d 项" % (len(checks), bad))
    return 0 if bad == 0 else 1


# --------------------------------------------------------------------------- 主流程
def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="长输入无前缀 TTFT 探针")
    ap.add_argument("--url", default="https://pinducloud.com.cn/v1")
    ap.add_argument("--model", default=DEFAULT_MODEL)
    ap.add_argument("--site", default="cn", help="站点：cn / global / video，决定 --pin-channel 用哪套令牌（默认 cn）")
    ap.add_argument("--pin-channel", type=int, default=0, help="渠道号，自动拼占位 Key")
    ap.add_argument("--key", default="", help="不推荐，优先用环境变量或 --pin-channel")
    ap.add_argument("--tokens", type=int, default=65536, help="目标输入 token 数")
    ap.add_argument("--rounds", type=int, default=20)
    ap.add_argument("--concurrency", type=int, default=5)
    ap.add_argument("--max-tokens", type=int, default=256, help="输出上限，够判首字即可")
    ap.add_argument("--reasoning-effort", default="low", help="留空则不传")
    ap.add_argument("--prefix-mode", choices=("unique", "shared"), default="unique",
                    help="unique=每轮全新前缀（无缓存）；shared=所有轮共用同一前缀（打缓存）")
    ap.add_argument("--prefix-tokens", type=int, default=0,
                    help="共享前缀的绝对 token 数（如 7360/14720/58880）；给了就用「前缀+每轮变化段」结构，"
                         "其余输入由变化段补足到 --tokens")
    ap.add_argument("--variable-lines", type=int, default=0,
                    help="配合 --filler-lines 手工指定每轮变化段行数（一般不用）")
    ap.add_argument("--warmup", type=int, default=-1,
                    help="预热请求数（写入缓存用）；默认 shared=1、unique=0")
    ap.add_argument("--prompt-cache-off", action="store_true", help="额外显式声明关闭缓存")
    ap.add_argument("--filler-lines", type=int, default=0, help="跳过标定，直接指定填充行数")
    ap.add_argument("--timeout", type=float, default=300.0)
    ap.add_argument("--out", default="")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--self-test", action="store_true")
    args = ap.parse_args(argv)

    if args.self_test:
        return self_test()

    cfg = {
        "url": args.url, "model": args.model, "key": "", "timeout": args.timeout,
        "max_tokens": args.max_tokens, "reasoning_effort": args.reasoning_effort or "",
        "concurrency": max(args.concurrency, 1), "prompt_cache_off": args.prompt_cache_off,
        "prefix_mode": args.prefix_mode, "shared_seed": SHARED_SEED,
        "prefix_tokens": args.prefix_tokens, "variable_lines": args.variable_lines,
    }
    warmup = args.warmup if args.warmup >= 0 else (1 if args.prefix_mode == "shared" else 0)

    if args.dry_run:
        waves = -(-args.rounds // cfg["concurrency"])
        print("计划：模型 %s　目标输入 %d token　共 %d 轮　并发 %d　%d 波　预热 %d 次"
              % (args.model, args.tokens, args.rounds, cfg["concurrency"], waves, warmup))
        if args.prefix_tokens:
            print("结构：共享前缀 %d token（system）+ 每轮变化段约 %d token（user）→ 预期 cached≈前缀"
                  % (args.prefix_tokens, max(args.tokens - args.prefix_tokens, 0)))
        elif args.prefix_mode == "shared":
            print("前缀：所有轮共用同一份填充（seed=0x%X）→ 预期 cached_tokens≈输入规模"
                  % cfg["shared_seed"])
        else:
            print("前缀：每轮全新随机前缀（无公共前缀）→ 预期 cached_tokens=0")
        print("请求数：%d 轮 + 1 次标定 + %d 次预热 = %d 次；输出上限 %d token/轮"
              % (args.rounds, warmup, args.rounds + 1 + warmup, args.max_tokens))
        print("计量：首事件 TTFT / 首 reasoning / 首正文 TTFT / 总耗时 / cached_tokens")
        return 0

    cfg["key"] = (pinned_key_for_channel(args.pin_channel, args.site)
                  if args.pin_channel else (args.key or key_from_env()))
    if not cfg["key"]:
        print("缺凭据：用 --pin-channel <渠道号> 或设置 SUPPLIER_API_KEY", file=sys.stderr)
        return 2

    log = lambda m: print("[%s] %s" % (time.strftime("%H:%M:%S"), m), flush=True)  # noqa: E731

    if args.filler_lines and not args.prefix_tokens:
        lines = args.filler_lines
        log("跳过标定，填充 %d 行" % lines)
    else:
        lines, _, per_line = calibrate(cfg, args.tokens, log)
        if args.prefix_tokens:
            if args.prefix_tokens >= args.tokens:
                raise SystemExit("--prefix-tokens 必须小于 --tokens")
            lines = max(int(round(args.prefix_tokens / per_line)), 1)
            var_lines = args.variable_lines or max(
                int(round((args.tokens - args.prefix_tokens) / per_line)), 1)
            cfg["variable_lines"] = var_lines
            log("结构：共享前缀约 %d token（%d 行）+ 每轮变化段 %d 行 ≈ %d token，合计约 %d token"
                % (args.prefix_tokens, lines, var_lines, args.tokens - args.prefix_tokens, args.tokens))

    waves = -(-args.rounds // cfg["concurrency"])
    recs: list[dict] = []
    warmups: list[dict] = []
    lock = threading.Lock()
    started = time.strftime("%Y-%m-%dT%H:%M:%S")

    for k in range(warmup):
        log("预热 %d/%d：写入前缀缓存" % (k + 1, warmup))
        w = one_round(cfg, 0, lines, seed=0xA50000)
        warmups.append(w)
        log("  预热 http=%s  首事件=%s ms  prompt=%s  cached=%s  cache_write=%s  %s"
            % (w["http"],
               "-" if w["ttft_event_ms"] is None else "%.0f" % w["ttft_event_ms"],
               w["prompt_tokens"], w["cached_tokens"], w["cache_write_tokens"],
               w["error"] or w["finish"] or ""))

    for wave in range(1, waves + 1):
        first = (wave - 1) * cfg["concurrency"] + 1
        batch = list(range(first, min(first + cfg["concurrency"], args.rounds + 1)))
        results: dict[int, dict] = {}

        def work(i: int) -> None:
            r = one_round(cfg, i, lines, seed=0xA50000 + i * 7919)
            with lock:
                results[i] = r

        threads = [threading.Thread(target=work, args=(i,), daemon=True) for i in batch]
        log("第 %d/%d 波启动：轮次 %s" % (wave, waves, batch))
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        for i in batch:
            recs.append(results[i])
            r = results[i]
            log("  轮 %02d  http=%s  首事件=%s ms  首正文=%s ms  总=%s ms  prompt=%s  cached=%s  %s"
                % (i, r["http"],
                   "-" if r["ttft_event_ms"] is None else "%.0f" % r["ttft_event_ms"],
                   "-" if r["ttft_content_ms"] is None else "%.0f" % r["ttft_content_ms"],
                   "-" if r["total_ms"] is None else "%.0f" % r["total_ms"],
                   r["prompt_tokens"], r["cached_tokens"], r["error"] or r["finish"] or ""))

    summary = summarize(recs)
    finished = time.strftime("%Y-%m-%dT%H:%M:%S")

    print("\n================ 汇总 ================")
    print("前缀口径 %s　预热 %d 次　请求 %d 轮，成功 %d，失败 %d，缓存命中 %d 轮"
          % ("shared（共享前缀）" if args.prefix_mode == "shared" else "unique（每轮全新）",
             warmup, summary["requests"], summary["ok"], summary["failed"], summary["cache_hits"]))
    for label, key in (("首事件 TTFT", "ttft_event_ms"), ("首 reasoning", "ttft_reasoning_ms"),
                       ("首正文 TTFT", "ttft_content_ms"), ("总耗时", "total_ms"),
                       ("输入 token", "prompt_tokens"), ("缓存读取", "cached_tokens")):
        s = summary.get(key) or {}
        if not s:
            continue
        unit = " token" if key in ("prompt_tokens", "cached_tokens") else " ms"
        print("  %-12s n=%d  min=%.0f  p50=%.0f  p90=%.0f  max=%.0f  mean=%.0f%s"
              % (label, s["n"], s["min"], s["p50"], s["p90"], s["max"], s["mean"], unit))
    fails = [r for r in recs if r.get("ttft_event_ms") is None]
    if fails:
        print("  失败轮：")
        for r in fails:
            print("    轮 %02d http=%s %s" % (r["round"], r["http"], r["error"]))

    out = pathlib.Path(args.out) if args.out else (
        pathlib.Path(__file__).resolve().parents[1] / "reports" / time.strftime("%Y-%m")
        / ("ttft_%dk_%s.json" % (round(args.tokens / 1024), args.prefix_mode)))
    out.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "meta": {
            "gateway": args.url, "model": args.model, "pin_channel": args.pin_channel or None,
            "target_tokens": args.tokens, "filler_lines": lines, "rounds": args.rounds,
            "concurrency": cfg["concurrency"], "waves": waves, "max_tokens": args.max_tokens,
            "reasoning_effort": args.reasoning_effort, "stream": True,
            "prefix_mode": args.prefix_mode, "shared_seed": cfg["shared_seed"],
            "prefix_tokens": args.prefix_tokens or None, "variable_lines": cfg["variable_lines"] or None,
            "warmup": warmup,
            "started_at": started, "finished_at": finished,
        },
        "summary": summary,
        "warmup": warmups,
        "rounds": recs,
    }
    out.write_text(json.dumps(payload, ensure_ascii=False, indent=1), encoding="utf-8")
    print("\n证据已写入：%s" % out)
    return 0 if summary["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
