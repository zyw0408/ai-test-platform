#!/usr/bin/env python3
# -*- coding: utf-8 -*-
r"""
probe_323_outlen.py —— 输出预算 / 思考 token 对解码速率的影响探针

适用：任意渠道 + 任意模型（默认 323 / deepseek-v4.1-flash）

要回答的问题：
  1. max_tokens 给小了，是不是预算全被"思考 token"吃掉、正文一个 token 都出不来？
  2. 网关日志里的 completion_tokens 是否含 reasoning_tokens（含 → 线上"输出"其实很小）？
  3. 思考段 与 正文段 的解码速率差多少（SLA 量的是哪一段）？
  4. 关思考（thinking disabled）后速率是否改变？

每个请求落一行 JSON，含：TTFT / TTLT / completion_tokens / reasoning_tokens / visible_tokens /
思考段速率 think_rate / 正文段速率 content_rate / rate_total / rate_visible / finish_reason。
结果追加写入 JSONL，重跑会自动跳过已完成的同名配置（省钱）。

用法：
  # 快检（4 请求，验证链路与思考占比）
  python scripts/probe_323_outlen.py --channel 323 --mode quick

  # 自定义矩阵（推荐，精确控成本）
  python scripts/probe_323_outlen.py --channel 323 --plan _tasks/323_plan.json --repeat 2

  # 内置矩阵
  python scripts/probe_323_outlen.py --channel 323 --mode matrix --bands 1k,8k,128k --budgets 256,4096
"""
from __future__ import annotations

import argparse
import json
import random
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))
from site_creds import resolve, base_url  # noqa: E402

MODEL_DEFAULT = "deepseek-v4.1-flash"
SITE = "cn"
BANDS = {"256": 256, "1024": 1024, "4096": 4096,
         "1k": 1000, "8k": 8000, "16k": 16384, "128k": 131072, "200k": 200000, "512k": 508529}

LONG_PROMPT = (
    "请输出一份尽可能长的编号清单，目标不少于 1500 条。要求：\n"
    "1. 每行一条，格式 `No.<序号>: <一句在分布式系统里真实成立、且与其他条目不重复的技术事实>`；\n"
    "2. 序号从 1 连续编号到 1500，不得跳号、不得合并、不得概括；\n"
    "3. 不要写开头语、不要写结尾总结、不要分段标题，只输出清单本身；\n"
    "4. 即使内容开始重复也必须继续编号，直到 1500 条结束。"
)
SHORT_PROMPT = "请用一句话说明什么是 KV cache，不超过 40 字。"

THINK_OFF_VARIANTS = {
    "thinking_disabled": {"thinking": {"type": "disabled"}},
    "enable_thinking_false": {"enable_thinking": False},
    "ctk_thinking_false": {"chat_template_kwargs": {"thinking": False}},
    "effort_none": {"reasoning_effort": "none"},
}


def make_filler(nonce: str, approx_tokens: int, chars_per_token: float) -> str:
    target_chars = int(approx_tokens * chars_per_token)
    atoms = [
        "在分布式推理系统中，批处理调度器会根据显存占用与请求优先级动态决定下一次组批的成员。",
        "张量并行的通信开销在跨节点场景下会成为瓶颈，因此需要把 all-reduce 的粒度控制在合理区间。",
        "前缀缓存把相同前缀的 KV 张量驻留在显存里，命中时可以跳过重复的 prefill 计算。",
        "解码阶段的每一步只生成一个 token，因此其耗时主要由显存带宽与批大小决定。",
        "推理网关在转发请求时需要保留 client 侧的请求标识，以便后端日志能够与账单对齐。",
        "长上下文场景下注意力的计算量随序列长度平方增长，但对解码阶段的影响主要体现在 KV 读取。",
        "并发升高时单请求的 TBT 会变长，因为每一步都要和其他请求分享同一批计算资源。",
        "量化能显著降低权重占用的显存，但需要确认反量化路径没有引入额外的算子开销。",
    ]
    rnd = random.Random(sum(ord(c) for c in nonce))
    out, size, i = [], 0, 0
    while size < target_chars:
        i += 1
        s = f"[{nonce}-{i:05d}] " + atoms[rnd.randrange(len(atoms))]
        out.append(s)
        size += len(s) + 1
    body = "\n".join(out)
    return (f"下面是一份第 {nonce} 号技术备忘录（仅作背景资料，不要复述）：\n"
            f"<doc>\n{body}\n</doc>\n\n读完后按用户指令作答。")


def chat_stream(base: str, key: str, model: str, messages: list, max_tokens: int,
                extra: dict | None = None, timeout: int = 900) -> dict:
    payload = {"model": model, "messages": messages, "max_tokens": max_tokens,
               "stream": True, "stream_options": {"include_usage": True}}
    if extra:
        payload.update(extra)
    req = urllib.request.Request(
        base.rstrip("/") + "/v1/chat/completions",
        data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        headers={"Authorization": "Bearer " + key, "Content-Type": "application/json"})
    t0 = time.time()
    ttft = last = None
    t_think_first = t_think_last = t_content_first = t_content_last = None
    n_think = n_content = 0
    usage, finish = {}, None
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            for raw in r:
                line = raw.decode("utf-8", "ignore").strip()
                if not line.startswith("data:"):
                    continue
                body = line[5:].strip()
                if body == "[DONE]":
                    break
                try:
                    chunk = json.loads(body)
                except json.JSONDecodeError:
                    continue
                if chunk.get("usage"):
                    usage = chunk["usage"]
                for ch in chunk.get("choices") or []:
                    d = ch.get("delta") or {}
                    txt = d.get("content") or ""
                    thk = d.get("reasoning_content") or d.get("reasoning") or ""
                    if txt or thk:
                        now = time.time()
                        ttft = ttft or now
                        last = now
                    if thk:
                        n_think += 1
                        t_think_first = t_think_first or now
                        t_think_last = now
                    if txt:
                        n_content += 1
                        t_content_first = t_content_first or now
                        t_content_last = now
                    if ch.get("finish_reason"):
                        finish = ch["finish_reason"]
    except urllib.error.HTTPError as e:
        return {"ok": False, "code": e.code, "error": e.read().decode("utf-8", "ignore")[:300]}
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "error": f"{type(e).__name__}: {str(e)[:250]}"}

    def span(a, b):
        return round(max((b or t0) - (a or t0), 0.001), 3)

    ttlt = last or time.time()
    comp = int(usage.get("completion_tokens") or 0)
    rt = int(((usage.get("completion_tokens_details") or {}).get("reasoning_tokens")) or 0)
    pt = int(usage.get("prompt_tokens") or 0)
    vis = max(comp - rt, 0)
    think_span = span(ttft, t_think_last) if t_think_last else 0.0
    content_span = span(t_content_first, t_content_last) if t_content_last else 0.0
    return {
        "ok": True,
        "prompt_tokens": pt,
        "completion_tokens": comp,
        "reasoning_tokens": rt,
        "visible_tokens": vis,
        "thinking_ratio": round(rt / comp, 3) if comp else None,
        "ttft": round((ttft or t0) - t0, 3),
        "ttlt": round(ttlt - t0, 3),
        "think_span": think_span,
        "content_span": content_span,
        "think_rate": round(rt / think_span, 1) if rt and think_span > 0.05 else None,
        "content_rate": round(vis / content_span, 1) if vis and content_span > 0.05 else None,
        "rate_total": round(comp / max(span(ttft, ttlt), 0.001), 1) if comp else None,
        "rate_visible": round(vis / max(span(ttft, ttlt), 0.001), 1) if comp else None,
        "chunks_think": n_think,
        "chunks_content": n_content,
        "finish_reason": finish,
        "hit_cap": finish == "length",
        "content_empty": vis == 0,
    }


def calibrate(base: str, key: str, model: str) -> float:
    probe = make_filler("calib", 1500, 1.0)
    r = chat_stream(base, key, model, [{"role": "user", "content": probe}], 8)
    if not r.get("ok") or not r.get("prompt_tokens"):
        print("[calib] 失败，回退 1.6 chars/token:", r, file=sys.stderr)
        return 1.6
    cpt = len(probe) / r["prompt_tokens"]
    print(f"[calib] chars={len(probe)} tokens={r['prompt_tokens']} -> {cpt:.3f} chars/token")
    return cpt


def build_plan(mode: str, bands: list[str], budgets: list[int], thinks: list[str], repeat: int):
    plan = []
    if mode == "quick":
        plan = [dict(band="8k", budget=256, think="on"),
                dict(band="8k", budget=4096, think="on"),
                dict(band="8k", budget=4096, think="off"),
                dict(band="512k", budget=4096, think="on")]
    else:
        for b in bands:
            for bud in budgets:
                plan.append(dict(band=b, budget=bud, think="on"))
            if b in ("8k", "512k"):
                plan.append(dict(band=b, budget=4096, think="off"))
    out = []
    for it in plan:
        if it["think"] not in thinks:
            continue
        for k in range(repeat):
            out.append({**it, "rep": k + 1})
    return out


def load_plan_arg(spec: dict) -> list[dict]:
    plan = []
    for it in spec.get("cells", []):
        for k in range(int(it.get("repeat", 1))):
            plan.append(dict(band=it["band"], budget=int(it["budget"]),
                             think=it.get("think", "on"), rep=k + 1))
    return plan


def med(vals):
    vals = sorted(v for v in vals if v is not None)
    return vals[len(vals) // 2] if vals else None


def fmt(v, nd=1, dash="-"):
    """安全格式化：None -> dash，避免 TypeError。"""
    if v is None:
        return dash
    if nd == 0:
        return str(int(v))
    return f"{v:.{nd}f}"


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--channel", default="323")
    ap.add_argument("--model", default=MODEL_DEFAULT)
    ap.add_argument("--site", default=SITE)
    ap.add_argument("--mode", choices=["quick", "matrix"], default="quick")
    ap.add_argument("--plan", default="", help="矩阵 JSON：{cells:[{band,budget,think,repeat}]}")
    ap.add_argument("--bands", default="1k,8k,128k,512k")
    ap.add_argument("--budgets", default="256,4096")
    ap.add_argument("--think", default="on,off")
    ap.add_argument("--repeat", type=int, default=1)
    ap.add_argument("--think-variant", default="thinking_disabled", choices=list(THINK_OFF_VARIANTS))
    ap.add_argument("--out", default="")
    ap.add_argument("--timeout", type=int, default=900)
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--summary-only", action="store_true", help="不发请求，只按已有 JSONL 重算汇总")
    a = ap.parse_args()

    base = base_url(a.site)
    if a.site == "cn" and base.startswith("http://"):
        # 国内站 http 会 301 到 https，urllib 跟随重定向时把 POST 降级成 GET
        base = base.replace("http://", "https://", 1)
    key = f"{resolve(a.site, 'token')}-{a.channel}"
    out_path = Path(a.out) if a.out else ROOT / "_tasks" / f"{a.channel}_outlen" / "results.jsonl"

    if a.plan:
        plan = load_plan_arg(json.loads(Path(a.plan).read_text(encoding="utf-8")))
    else:
        bands = [b.strip() for b in a.bands.split(",") if b.strip()]
        budgets = [int(x) for x in a.budgets.split(",") if x.strip()]
        thinks = [t.strip() for t in a.think.split(",") if t.strip()]
        plan = build_plan(a.mode, bands, budgets, thinks, a.repeat)
    print(f"base={base} channel={a.channel} model={a.model} plan={len(plan)} -> {out_path}")

    done = set()
    if out_path.exists():
        for line in out_path.read_text(encoding="utf-8").splitlines():
            try:
                r = json.loads(line)
            except json.JSONDecodeError:
                continue
            if r.get("ok"):
                done.add((r["band"], r["budget"], r["think"], r["rep"]))
        if done:
            print(f"  已完成 {len(done)} 条，将跳过")

    cpt = 1.6 if (a.dry_run or a.summary_only) else calibrate(base, key, a.model)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    results = []
    for i, step in enumerate(plan, 1):
        band, budget, think = step["band"], step["budget"], step["think"]
        label = f"[{i}/{len(plan)}] {band} budget={budget} think={think} rep={step['rep']}"
        if (band, budget, think, step["rep"]) in done:
            print(label, "skip(done)")
            continue
        nonce = f"{a.channel}{band}{budget}{step['rep']}{int(time.time()) % 100000}"
        user = (make_filler(nonce, max(BANDS[band] - 300, 200), cpt) + "\n\n" +
                (LONG_PROMPT if budget >= 1024 else SHORT_PROMPT))
        extra = THINK_OFF_VARIANTS[a.think_variant] if think == "off" else None
        if a.dry_run:
            print(label, f"| prompt_chars≈{len(user)} | extra={extra}")
            continue
        r = chat_stream(base, key, a.model, [{"role": "user", "content": user}],
                        budget, extra, a.timeout)
        rec = {**step, "model": a.model, "channel": a.channel,
               "ts": time.strftime("%Y-%m-%d %H:%M:%S"), **r}
        results.append(rec)
        with out_path.open("a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")
        if r.get("ok"):
            print(f"{label} prompt={r['prompt_tokens']} comp={r['completion_tokens']} "
                  f"think={r['reasoning_tokens']}({r['thinking_ratio']}) vis={r['visible_tokens']} "
                  f"ttft={r['ttft']}s think_rate={r['think_rate']} content_rate={r['content_rate']} "
                  f"rate_tot={r['rate_total']} fr={r['finish_reason']}")
        else:
            print(label, "FAILED", r)
        time.sleep(0.4)

    rows = results
    if not rows and out_path.exists():
        rows = [json.loads(x) for x in out_path.read_text(encoding="utf-8").splitlines() if x.strip()]
    if not rows:
        return 0
    legacy = sum(1 for r in rows if r.get("ok") and "content_empty" not in r)
    if legacy:
        print(f"[warn] 其中 {legacy} 条是旧版脚本记录（无 content_empty/think_rate 字段），相关列显示 -")
    print("\n==== 汇总（同配置取中位）====")
    print(f"{'档位':>6s}{'预算':>7s}{'思考':>5s}{'n':>3s}{'prompt':>9s}{'comp':>7s}{'think%':>8s}"
          f"{'vis':>6s}{'TTFT':>7s}{'think_r':>8s}{'cont_r':>8s}{'rate_tot':>9s}{'空正文%':>8s}{'截断%':>7s}")
    groups: dict[tuple, list] = {}
    for r in rows:
        if r.get("ok"):
            groups.setdefault((r["band"], r["budget"], r["think"]), []).append(r)
    for (band, bud, think), rs in sorted(groups.items()):
        tagged = [x for x in rs if "content_empty" in x]
        empty = (sum(1 for x in tagged if x["content_empty"]) / len(tagged) * 100) if tagged else None
        cap = sum(1 for x in rs if x.get("hit_cap")) / len(rs) * 100
        tr = med([x.get("thinking_ratio") for x in rs])
        print(f"{band:>6s}{bud:7d}{think:>5s}{len(rs):3d}{fmt(med([x['prompt_tokens'] for x in rs]), 0):>9s}"
              f"{fmt(med([x['completion_tokens'] for x in rs]), 0):>7s}"
              f"{fmt((tr or 0) * 100, 1):>8s}"
              f"{fmt(med([x['visible_tokens'] for x in rs]), 0):>6s}"
              f"{fmt(med([x['ttft'] for x in rs]), 2):>7s}"
              f"{fmt(med([x.get('think_rate') for x in rs]), 1):>8s}"
              f"{fmt(med([x.get('content_rate') for x in rs]), 1):>8s}"
              f"{fmt(med([x['rate_total'] for x in rs]), 1):>9s}"
              f"{fmt(empty, 0):>8s}{fmt(cap, 0):>7s}")

    print("\n==== 逐条明细 ====")
    print(f"{'#':>2s}{'档位':>6s}{'预算':>6s}{'思考':>5s}{'prompt':>8s}{'comp':>6s}{'think':>7s}"
          f"{'vis':>6s}{'TTFT':>7s}{'TTLT':>7s}{'think_r':>8s}{'cont_r':>8s}{'rate':>7s}{'fr':>7s}")
    for i, r in enumerate([x for x in rows if x.get("ok")], 1):
        print(f"{i:2d}{r['band']:>6s}{r['budget']:6d}{r['think']:>5s}"
              f"{fmt(r['prompt_tokens'], 0):>8s}{fmt(r['completion_tokens'], 0):>6s}"
              f"{fmt(r['reasoning_tokens'], 0):>7s}{fmt(r['visible_tokens'], 0):>6s}"
              f"{fmt(r['ttft'], 2):>7s}{fmt(r['ttlt'], 2):>7s}"
              f"{fmt(r.get('think_rate'), 1):>8s}{fmt(r.get('content_rate'), 1):>8s}"
              f"{fmt(r['rate_total'], 1):>7s}{str(r.get('finish_reason')):>7s}")
    print(f"\n结果：{out_path}")
    return 0


if __name__ == "__main__":
    sys.exit(main())

