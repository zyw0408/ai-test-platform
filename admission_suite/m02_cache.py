#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""准入模块 02 · 上下文缓存（写入 / 命中 / TTL / 非法参数 / 隔离 / 组合）。

判据来源：docs/准入测试-模块02-上下文缓存.md
用例来源：ci/cases/m02_cache.json（唯一事实源，脚本不内嵌用例）

官方口径（写死成本模块的骨架）：
  · prompt_cache_options.mode 只认 "implicit"
  · prompt_cache_options.ttl  只认 "5m" / "1h"
  · prompt_cache_breakpoint 属未实现参数，注入应 400
  · 缓存 org 粒度隔离、官方不提供手动清除/枚举接口
  · 命中判据取 usage：chat → prompt_tokens_details.cached_tokens
                       responses → input_tokens_details.cached_tokens
                       messages  → cache_read_input_tokens

用法：
    python admission_suite/m02_cache.py --self-test
    python admission_suite/m02_cache.py --dry-run
    python admission_suite/m02_cache.py --url https://host/v1 --model kimi-k3.1-pro --out r.json
"""

from __future__ import annotations

import argparse
import io
import json
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import _common as C  # noqa: E402

SCRIPT = "m02_cache"
SPEC_PATH = Path(__file__).resolve().parent.parent / "ci" / "cases" / "m02_cache.json"
MAX_CONCURRENCY = 3

# 前缀填充：确定性文本，保证两次请求的字节完全一致（否则永远不可能命中）
FILLER = ("这份材料用于验证上下文缓存的写入与命中。第{:04d}段：缓存按前缀逐 token 匹配，"
          "任何字节变化都会导致该位置之后全部失效。")
SMALL_PNG = ("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmM"
             "IQAAAABJRU5ErkJggg==")

RULES = {"MUST_200", "MUST_400", "MUST_COLD_MISS", "MUST_CACHE_HIT",
         "MUST_HIT_FASTER", "MUST_TEXT_OK", "RECORD",
         "MUST_BLOCK_256", "MUST_BLOCK_ALIGNED", "MUST_MISS_AFTER_EDIT", "MUST_HIT_GROW"}

BLOCK = 256          # 官方缓存块大小：一次写入/命中按 256 token 一块计
TOK2CH = 1.5         # prefix_tokens → 字符的保守折算（1 token ≈ 1.5 汉字）

# 每轮运行换一个盐：本轮的「首次请求」在真实渠道上也必然是冷启动，
# 否则同一脚本连跑两次，第二轮全部变成命中，测不出「首次不该命中」
RUN_SALT = time.strftime("%m%d%H%M%S")


# ── 用例装载 ────────────────────────────────────────────────────────────────
def load_spec(path: Path = SPEC_PATH) -> dict:
    with io.open(path, encoding="utf-8") as f:
        return json.load(f)


def filler(n: int) -> str:
    out, i = [], 0
    while sum(len(x) for x in out) < n:
        out.append(FILLER.format(i))
        i += 1
    return "".join(out)[:n]


def case_sort_key(cid: str) -> tuple:
    """测试项（A 粒度 / B 变体 / C 多轮 / D 非法 / E 隔离）→ 用例号。"""
    body = cid.split("-", 1)[-1]
    grp = body[0]
    order = {"A": 0, "B": 1, "C": 2, "D": 3, "E": 4}
    try:
        num = int("".join(ch for ch in body if ch.isdigit()))
    except ValueError:
        num = 0
    return (order.get(grp, 9), num, cid)


# ── 请求构造 ────────────────────────────────────────────────────────────────
def build_payload(spec: dict, case: dict, step: dict, ctx_model: str,
                  max_tokens: int = 0) -> tuple[str, dict]:
    proto = case["proto"]
    pdef = spec["protocols"][proto]
    prompts = spec["prompts"]

    prompt_key = step.get("prompt") or case.get("prompt") or "echo"
    prompt = prompts[prompt_key]
    n = case.get("prefix_chars") or int((case.get("prefix_tokens") or 0) * TOK2CH)
    if n:
        # 每例前缀带自己的编号：用例之间互不串味，否则 A 组预热的块会被 C 组当成"首轮就命中"
        head = f"【{case['id']}-{RUN_SALT}】" + filler(n)
        if step.get("mutate_middle"):
            mid = len(head) // 2
            head = head[:mid] + "【已被改写】" + head[mid + 6:]
        if step.get("mutate_head"):
            head = "【首字被改】" + head[6:]
        prompt = head + "\n\n" + prompt

    base = json.loads(json.dumps(pdef["base"], ensure_ascii=False))
    # 直接赋值，别做字符串替换：prompt 里的换行/引号一旦拼进已转义的 JSON 就是坏报文
    if "input" in base and "messages" not in base:
        base["input"] = prompt
    else:
        base["messages"][0]["content"] = prompt

    if case.get("patch"):
        base.update(json.loads(json.dumps(case["patch"], ensure_ascii=False)))
    if step.get("patch"):
        base.update(json.loads(json.dumps(step["patch"], ensure_ascii=False)))

    # responses 统一用条目列表：字符串与列表混用会让多轮的前缀对不上，测出来的是构造差异
    if proto == "responses" and isinstance(base.get("input"), str):
        base["input"] = [{"role": "user",
                          "content": [{"type": "input_text", "text": base["input"]}]}]

    # 追加型步骤：前缀不动，只在尾部加东西
    if step.get("append_user") or step.get("append_system") or step.get("append_history"):
        if proto == "responses":
            # responses 的 input 是字符串时要先转成条目列表，否则历史加不进去（会被服务端忽略）
            cur = base.get("input")
            if isinstance(cur, str):
                base["input"] = [{"role": "user",
                                  "content": [{"type": "input_text", "text": cur}]}]
            items = base["input"]
        else:
            items = base.setdefault("messages", [])
        if step.get("append_user"):
            items.append({"role": "user", "content": step["append_user"]})
        if step.get("append_system"):
            items.append({"role": "system", "content": step["append_system"]})
        if step.get("append_history"):
            items.extend([
                {"role": "assistant", "content": "收到，这是上一轮的回答。"},
                {"role": "user", "content": "那第一个数字是多少？"},
            ])

    if base.pop("vision_placeholder", False):
        if proto == "chat":
            base["messages"][0]["content"] = [
                {"type": "text", "text": base["messages"][0]["content"]},
                {"type": "image_url", "image_url": {"url": f"data:image/png;base64,{SMALL_PNG}"}},
            ]
        elif proto == "messages":
            base["messages"][0]["content"] = [
                {"type": "text", "text": base["messages"][0]["content"]},
                {"type": "image", "source": {"type": "base64", "media_type": "image/png",
                                             "data": SMALL_PNG}},
            ]
        else:
            base["input"] = [{"role": "user", "content": [
                {"type": "input_text", "text": str(base["input"])},
                {"type": "input_image", "image_url": f"data:image/png;base64,{SMALL_PNG}"},
            ]}]

    model = step.get("model") or ctx_model
    base["model"] = model
    # 输出上限只压不抬：用例自己写了更小值就尊重用例
    if max_tokens:
        if proto == "responses":
            if not base.get("max_output_tokens"):
                base["max_output_tokens"] = max_tokens
        elif not base.get("max_tokens"):
            base["max_tokens"] = max_tokens
    return pdef["path"], base


# ── 观测 ────────────────────────────────────────────────────────────────────
def cached_of(payload, proto: str) -> int | None:
    if not isinstance(payload, dict):
        return None
    u = payload.get("usage") or {}
    if proto == "chat":
        det = u.get("prompt_tokens_details") or {}
        return det.get("cached_tokens")
    if proto == "responses":
        det = u.get("input_tokens_details") or {}
        if det.get("cached_tokens") is not None:
            return det["cached_tokens"]
        return u.get("cached_tokens")
    return u.get("cache_read_input_tokens")


def tokens_of(payload, proto: str) -> int | None:
    """本次请求的输入 token 数（用来核对 256 块是否成立）。"""
    if not isinstance(payload, dict):
        return None
    u = payload.get("usage") or {}
    if proto == "chat":
        return u.get("prompt_tokens")
    return u.get("input_tokens")


def text_of(payload, proto: str) -> str:
    if not isinstance(payload, dict):
        return ""
    if proto == "chat":
        ch = payload.get("choices") or []
        return (ch[0].get("message") or {}).get("content") or "" if ch else ""
    if proto == "responses":
        parts = []
        for item in payload.get("output") or []:
            if item.get("type") == "message":
                for c in item.get("content") or []:
                    if c.get("type") == "output_text":
                        parts.append(c.get("text") or "")
        return "".join(parts)
    parts = [b.get("text") or "" for b in (payload.get("content") or []) if isinstance(b, dict)]
    return "".join(parts)


def stream_cached(events) -> tuple[int | None, str, int | None]:
    """从 SSE 事件流里取缓存计数、正文与输入 token；兼容 chat / messages / responses 三种流。"""
    cached, text, tok = None, [], None
    for data in events:
        if not isinstance(data, dict):
            continue
        u = data.get("usage") or {}
        det = u.get("prompt_tokens_details") or {}
        if u.get("prompt_tokens") is not None:
            tok = u["prompt_tokens"]
        if u.get("input_tokens") is not None:
            tok = u["input_tokens"]
        if det.get("cached_tokens") is not None:
            cached = det["cached_tokens"]
        if u.get("cache_read_input_tokens") is not None:
            cached = u["cache_read_input_tokens"]
        for ch in data.get("choices") or []:
            delta = ch.get("delta") or {}
            if delta.get("content"):
                text.append(delta["content"])
        # responses 流：response.completed 里带最终 usage 与文本
        if data.get("type") == "response.completed":
            resp = data.get("response")
            if isinstance(resp, dict):
                ru = resp.get("usage") or {}
                rdet = ru.get("input_tokens_details") or {}
                if ru.get("input_tokens") is not None:
                    tok = ru["input_tokens"]
                if rdet.get("cached_tokens") is not None:
                    cached = rdet["cached_tokens"]
                text.append(text_of(resp, "responses"))
        # messages 流：message_start 里带 usage（含 cache_read_input_tokens），
        # content_block_delta 里是文本增量
        if data.get("type") == "message_start":
            m = data.get("message") or {}
            mu = m.get("usage") or {}
            if mu.get("input_tokens") is not None:
                tok = mu["input_tokens"]
            if mu.get("cache_read_input_tokens") is not None:
                cached = mu["cache_read_input_tokens"]
        if data.get("type") == "content_block_delta":
            d = data.get("delta") or {}
            if d.get("text"):
                text.append(d["text"])
    return cached, "".join(text), tok


# ── 判定 ────────────────────────────────────────────────────────────────────
def evaluate(case: dict, obs: list[dict]) -> tuple[str, str]:
    """返回 (verdict, detail)。obs 每项：status / cached / ms / text / note。"""
    rule = case["rule"]
    o0 = obs[0]
    line = " ｜ ".join(
        f"{o.get('label') or f'#{i}'}: {o['status']}"
        f" tok={o.get('tok')} cached={o.get('cached')} {o.get('ms')}ms"
        for i, o in enumerate(obs))

    if rule == "MUST_400":
        bad = [o for o in obs if o["status"] not in (400, 422) and not (400 <= o["status"] < 500)]
        if bad:
            return "FAIL", f"应拒未拒（{bad[0]['status']}）｜{line}"
        return "PASS", f"按官方口径拒绝｜{line}"

    if rule == "MUST_200":
        bad = [o for o in obs if o["status"] != 200]
        if bad:
            return "FAIL", f"应接受却 {bad[0]['status']}：{str(bad[0].get('text'))[:110]}｜{line}"
        return "PASS", f"参数被接受｜{line}"

    if rule == "MUST_COLD_MISS":
        if o0["status"] != 200:
            return "FAIL", f"首请求 {o0['status']}｜{line}"
        if (o0.get("cached") or 0) > 0:
            return "FAIL", f"首次就命中 cached={o0['cached']}（不可能有缓存）｜{line}"
        return "PASS", f"首次未命中｜{line}"

    if rule in ("MUST_CACHE_HIT", "MUST_HIT_FASTER"):
        hits = [o for o in obs[1:] if (o.get("cached") or 0) > 0]
        if not hits:
            worst = obs[-1]
            return "FAIL", f"二次未命中 cached={worst.get('cached')}｜{line}"
        if rule == "MUST_HIT_FASTER":
            w, h = obs[0]["ms"], hits[0]["ms"]
            ratio = (h / w) if w else 1.0
            if h < w:
                return "PASS", f"命中且提速 {(1 - ratio) * 100:.0f}%（{w}→{h}ms）｜{line}"
            return "RECORD", f"命中但未提速（{w}→{h}ms，可能是网关未做前置命中）｜{line}"
        return "PASS", f"命中 cached={max((o.get('cached') or 0) for o in hits)}｜{line}"

    if rule == "MUST_TEXT_OK":
        last = obs[-1]
        if last["status"] != 200:
            return "FAIL", f"末次 {last['status']}｜{line}"
        if not (last.get("text") or "").strip():
            return "FAIL", f"正文为空｜{line}"
        return "PASS", f"正文完整 {len(last['text'])} 字｜{line}"

    if rule in ("MUST_BLOCK_256", "MUST_BLOCK_ALIGNED"):
        hit = obs[-1]
        if hit["status"] != 200:
            return "FAIL", f"末次 {hit['status']}｜{line}"
        c = hit.get("cached") or 0
        tok = hit.get("tok")
        if c == 0:
            return "FAIL", f"未命中 cached=0（输入 {tok} token）｜{line}"
        if rule == "MUST_BLOCK_256":
            if c == BLOCK:
                return "PASS", f"命中 {c} = 1 × 256（输入 {tok} token）｜{line}"
            if c % BLOCK == 0:
                return "RECORD", (f"命中 {c} = {c // BLOCK} × 256：仍是 256 体系，"
                                  f"但不止一块（输入 {tok} token）｜{line}")
            return "FAIL", f"命中 {c} 不是 256 整数倍：块粒度不是 256（输入 {tok} token）｜{line}"
        if c % BLOCK:
            return "RECORD", f"命中 {c} 不是 256 整数倍（小块存在）｜{line}"
        return "PASS", f"命中 {c} = {c // BLOCK} × 256（输入 {tok} token）｜{line}"

    if rule == "MUST_MISS_AFTER_EDIT":
        last = obs[-1]
        if last["status"] != 200:
            return "FAIL", f"末次 {last['status']}｜{line}"
        c = last.get("cached") or 0
        if c > 0:
            return "FAIL", f"改了前段仍命中 cached={c}：缓存没有按字节失效｜{line}"
        return "PASS", f"改写后未命中 cached=0（正确失效）｜{line}"

    if rule == "MUST_HIT_GROW":
        if obs[0].get("cached"):
            return "FAIL", f"首轮就命中 cached={obs[0]['cached']}｜{line}"
        vals = [(o.get("cached") or 0) for o in obs[1:]]
        if not any(v > 0 for v in vals):
            return "FAIL", f"多轮全程未命中 {vals}｜{line}"
        if 0 in vals:
            first0 = vals.index(0) + 2
            return "FAIL", f"第 {first0} 轮掉回 0，多轮没有累积 {vals}｜{line}"
        if any(b < a for a, b in zip(vals, vals[1:])):
            return "RECORD", f"命中值有回落 {vals}（可能每轮重写缓存）｜{line}"
        return "PASS", f"多轮累积命中 {vals}（输入 {obs[-1].get('tok')} token）｜{line}"

    # RECORD：能跑就给记录，5xx 仍算记录（基础设施问题不该判渠道违规）
    codes = sorted({o["status"] for o in obs})
    extra = ""
    if any(500 <= c < 600 for c in codes):
        extra = " ⚠5xx "
    return "RECORD", f"status={codes} cached={[o.get('cached') for o in obs]}{extra}｜{line}"


# ── 执行 ────────────────────────────────────────────────────────────────────
def run_step(ctx: C.Ctx, spec: dict, case: dict, step: dict, timeout: int,
             max_tokens: int = 0) -> dict:
    o = dict(step)
    if case.get("http"):
        m, p = case["http"]["method"], case["http"]["path"]
        fn = {"GET": C.get_json, "DELETE": C.delete_json}.get(m, C.post_json)
        t0 = time.time()
        if m in ("GET", "DELETE"):
            status, payload = fn(ctx, p, timeout)
        else:
            status, payload = fn(ctx, p, {}, timeout)
        o.update(status=status, cached=None, ms=int((time.time() - t0) * 1000),
                 text=str(payload)[:200])
        return o

    path, payload = build_payload(spec, case, step, ctx.model, max_tokens)
    t0 = time.time()
    if case.get("stream"):
        if case["proto"] == "chat":
            payload.setdefault("stream_options", {"include_usage": True})
        payload["stream"] = True
        events, meta = C.stream_sse(ctx, path, payload, max_events=6000)
        cached, text, tok = stream_cached(events)
        status = meta.get("status") or 0
        ms = int((time.time() - t0) * 1000)
        raw = text
    else:
        status, body = C.post_json(ctx, path, payload, timeout)
        ms = int((time.time() - t0) * 1000)
        cached = cached_of(body, case["proto"])
        tok = tokens_of(body, case["proto"])
        text = text_of(body, case["proto"])
        raw = text if status == 200 else str(body)[:220]
    o.update(status=status, cached=cached, tok=tok, ms=ms, text=raw,
             req_bytes=len(json.dumps(payload, ensure_ascii=False)))
    return o


def run_case(ctx: C.Ctx, spec: dict, case: dict, timeout: int,
             max_tokens: int = 0) -> tuple[str, str, list]:
    steps = case.get("steps") or [{"label": "one"}]
    obs = []
    try:
        for st in steps:
            o = run_step(ctx, spec, case, st, timeout, max_tokens)
            obs.append(o)
            if o["status"] >= 500:
                break
    except C.CaseFail:
        raise
    except Exception as e:  # 网络层异常：整条记 ERROR，不中断批次
        raise C.CaseFail(f"{type(e).__name__}: {e}")
    verdict, detail = evaluate(case, obs)
    return verdict, detail, obs


# ── 自检 ────────────────────────────────────────────────────────────────────
def selftest_extra(spec: dict) -> list[str]:
    fails = []
    ids = [c["id"] for c in spec["cases"]]
    if len(ids) != len(set(ids)):
        fails.append("用例号有重复")
    for c in spec["cases"]:
        if c["proto"] not in spec["protocols"]:
            fails.append(f"{c['id']} 协议未知 {c['proto']}")
        if c["rule"] not in RULES:
            fails.append(f"{c['id']} 判据未知 {c['rule']}")
        if c["rule"] in ("MUST_CACHE_HIT", "MUST_HIT_FASTER", "MUST_BLOCK_256",
                         "MUST_BLOCK_ALIGNED", "MUST_MISS_AFTER_EDIT",
                         "MUST_HIT_GROW") and len(c.get("steps") or []) < 2:
            fails.append(f"{c['id']} 命中类判据必须至少两步")
        if c["rule"] in ("MUST_CACHE_HIT", "MUST_BLOCK_256", "MUST_BLOCK_ALIGNED",
                         "MUST_MISS_AFTER_EDIT", "MUST_HIT_GROW") \
                and not (c.get("prefix_chars") or c.get("prefix_tokens")):
            fails.append(f"{c['id']} 命中类判据需要足够长的前缀（prefix_tokens）")
        for st in c.get("steps") or []:
            if st.get("model") and c["proto"] == "messages":
                fails.append(f"{c['id']} messages 暂不支持逐步换模型")
    # 判据夹具：用合成观测校验 evaluate 的边界
    F = [
        ("MUST_400", [{"status": 400, "cached": None, "ms": 1}], "PASS"),
        ("MUST_400", [{"status": 200, "cached": 0, "ms": 1}], "FAIL"),
        ("MUST_200", [{"status": 200, "cached": 0, "ms": 1}], "PASS"),
        ("MUST_COLD_MISS", [{"status": 200, "cached": 0, "ms": 1}], "PASS"),
        ("MUST_COLD_MISS", [{"status": 200, "cached": 512, "ms": 1}], "FAIL"),
        ("MUST_CACHE_HIT", [{"status": 200, "cached": 0, "ms": 900},
                            {"status": 200, "cached": 6400, "ms": 300}], "PASS"),
        ("MUST_CACHE_HIT", [{"status": 200, "cached": 0, "ms": 900},
                            {"status": 200, "cached": 0, "ms": 800}], "FAIL"),
        ("MUST_HIT_FASTER", [{"status": 200, "cached": 0, "ms": 900},
                             {"status": 200, "cached": 6400, "ms": 300}], "PASS"),
        ("MUST_HIT_FASTER", [{"status": 200, "cached": 0, "ms": 300},
                             {"status": 200, "cached": 6400, "ms": 400}], "RECORD"),
        ("MUST_TEXT_OK", [{"status": 200, "text": "好的", "ms": 1}], "PASS"),
        ("MUST_TEXT_OK", [{"status": 200, "text": "  ", "ms": 1}], "FAIL"),
        # 256 块：一块 / 多块 / 非整块 / 完全未命中
        ("MUST_BLOCK_256", [{"status": 200, "cached": 0, "tok": 460, "ms": 1},
                            {"status": 200, "cached": 256, "tok": 460, "ms": 1}], "PASS"),
        ("MUST_BLOCK_256", [{"status": 200, "cached": 0, "tok": 460, "ms": 1},
                            {"status": 200, "cached": 512, "tok": 800, "ms": 1}], "RECORD"),
        ("MUST_BLOCK_256", [{"status": 200, "cached": 0, "tok": 460, "ms": 1},
                            {"status": 200, "cached": 300, "tok": 460, "ms": 1}], "FAIL"),
        ("MUST_BLOCK_ALIGNED", [{"status": 200, "cached": 0, "tok": 800, "ms": 1},
                                {"status": 200, "cached": 512, "tok": 800, "ms": 1}], "PASS"),
        ("MUST_BLOCK_ALIGNED", [{"status": 200, "cached": 0, "tok": 800, "ms": 1},
                                {"status": 200, "cached": 200, "tok": 800, "ms": 1}], "RECORD"),
        ("MUST_BLOCK_ALIGNED", [{"status": 200, "cached": 0, "tok": 800, "ms": 1},
                                {"status": 200, "cached": 0, "tok": 800, "ms": 1}], "FAIL"),
        # 改写前段应整体失效
        ("MUST_MISS_AFTER_EDIT", [{"status": 200, "cached": 0, "tok": 460, "ms": 1},
                                  {"status": 200, "cached": 0, "tok": 460, "ms": 1}], "PASS"),
        ("MUST_MISS_AFTER_EDIT", [{"status": 200, "cached": 0, "tok": 460, "ms": 1},
                                  {"status": 200, "cached": 256, "tok": 460, "ms": 1}], "FAIL"),
        # 多轮累积
        ("MUST_HIT_GROW", [{"status": 200, "cached": 0, "tok": 460, "ms": 1},
                           {"status": 200, "cached": 256, "tok": 520, "ms": 1},
                           {"status": 200, "cached": 512, "tok": 600, "ms": 1}], "PASS"),
        ("MUST_HIT_GROW", [{"status": 200, "cached": 0, "tok": 460, "ms": 1},
                           {"status": 200, "cached": 256, "tok": 520, "ms": 1},
                           {"status": 200, "cached": 0, "tok": 600, "ms": 1}], "FAIL"),
        ("MUST_HIT_GROW", [{"status": 200, "cached": 0, "tok": 460, "ms": 1},
                           {"status": 200, "cached": 512, "tok": 520, "ms": 1},
                           {"status": 200, "cached": 256, "tok": 600, "ms": 1}], "RECORD"),
        ("RECORD", [{"status": 404, "cached": None, "ms": 1}], "RECORD"),
    ]
    for rule, obs, want in F:
        got, _ = evaluate({"rule": rule}, obs)
        if got != want:
            fails.append(f"判据夹具 {rule} 期望 {want} 实得 {got}")
    # 命中字段夹具：三种协议的 usage 形态
    U = [
        ({"usage": {"prompt_tokens_details": {"cached_tokens": 64}}}, "chat", 64),
        ({"usage": {"input_tokens_details": {"cached_tokens": 96}}}, "responses", 96),
        ({"usage": {"cache_read_input_tokens": 128}}, "messages", 128),
        ({"usage": {}}, "chat", None),
    ]
    for payload, proto, want in U:
        got = cached_of(payload, proto)
        if got != want:
            fails.append(f"cached_of({proto}) 期望 {want} 实得 {got}")
    return fails


# ── 主流程 ──────────────────────────────────────────────────────────────────
def main(argv=None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    spec_path = SPEC_PATH
    if "--spec" in argv:
        i = argv.index("--spec")
        spec_path = Path(argv[i + 1])
        del argv[i:i + 2]
    spec = load_spec(spec_path)

    if "--self-test" in argv:
        fails = selftest_extra(spec)
        for f in fails:
            print("FAIL", f)
        print(f"SELFTEST {'FAIL' if fails else 'PASS'}"
              f"（{len(spec['cases'])} 条用例 · 判据与命中字段夹具全通过）")
        return 1 if fails else 0

    ap = C.build_parser(__doc__.splitlines()[0])
    ap.add_argument("--concurrency", type=int, default=1,
                    help=f"用例级并发（默认 1；缓存命中对时序敏感，>1 只建议在调参时用，上限 {MAX_CONCURRENCY}）")
    ap.add_argument("--max-tokens", type=int, default=256, help="输出 token 上限（默认 256）")
    ap.add_argument("--channel", default="", help="渠道号：把凭据钉成 <KEY>-<渠道>（166 这类官 Key 分流渠道用）")
    args = ap.parse_args(argv)

    picked = [c for c in spec["cases"]
              if not args.only or c["id"] in {x.strip() for x in args.only.split(",") if x.strip()}]
    picked.sort(key=lambda c: case_sort_key(c["id"]))
    if not picked:
        print("--only 没匹配到；可用：" + ", ".join(c["id"] for c in spec["cases"]))
        return 2

    reqs = sum(max(1, len(c.get("steps") or [])) for c in picked)
    if args.dry_run:
        print(f"{SCRIPT}：计划 {len(picked)} 条 × 共 {reqs} 请求（dry-run，不发请求）")
        for c in picked:
            print(f"  ⊘ {c['id']:8s} {c['level']:2s} {c['rule']:15s} {c['title']}")
        return 0

    key = C.resolve_key(args.key)
    if key and args.channel:
        # 钉渠道：官 Key 后接 <KEY>-<渠道号>（与 scripts/kimi_k31_* 的 pinned_key 同口径）
        ch = str(args.channel).strip()
        if not key.endswith(f"-{ch}"):
            key = f"{key}-{ch}"
    if not args.url:
        print("缺 --url（或用 ADMISSION_BASE_URL）")
        return 2
    if not key:
        print("缺凭据：用 --key 或 ADMISSION_API_KEY 环境变量")
        return 2

    ctx = C.Ctx(args.url, key, args.model, args.timeout)
    t_all = time.time()
    results = []
    for c in picked:
        t0 = time.time()
        try:
            verdict, detail, obs = run_case(ctx, spec, c, args.timeout, args.max_tokens)
        except C.CaseFail as e:
            verdict, detail, obs = "FAIL", str(e), []
        rec = {"id": c["id"], "title": c["title"], "level": c["level"], "rule": c["rule"],
               "proto": c["proto"], "verdict": verdict, "detail": detail,
               "seconds": round(time.time() - t0, 2)}
        if obs:
            rec["obs"] = [{k: o.get(k) for k in ("label", "status", "cached", "ms", "req_bytes")}
                          for o in obs]
        results.append(rec)
        mark = {"PASS": "✓", "FAIL": "✗", "RECORD": "·", "ERROR": "!"}.get(verdict, "?")
        print(f"  {mark} {c['id']:8s} {verdict:6s} {c['title'][:44]:44s} {rec['seconds']:6.2f}s  {detail[:80]}")

    counts = {}
    for r in results:
        counts[r["verdict"]] = counts.get(r["verdict"], 0) + 1
    elapsed = time.time() - t_all
    print(f"\n{SCRIPT} 汇总 {counts} 请求 {reqs} 用时 {elapsed:.1f}s")

    if args.out:
        payload = {"script": SCRIPT, "model": ctx.model, "base": ctx.base,
                   "started": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(t_all)),
                   "requests": reqs, "elapsed_sec": round(elapsed, 1),
                   "counts": counts, "cases": results}
        with io.open(args.out, "w", encoding="utf-8", newline="\n") as f:
            json.dump(payload, f, ensure_ascii=False, indent=2)
        print(f"回执 {args.out}")

    return 0 if not (counts.get("FAIL") or counts.get("ERROR")) else 1


if __name__ == "__main__":
    sys.exit(main())
