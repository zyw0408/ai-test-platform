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
         "MUST_BLOCK_256", "MUST_BLOCK_ALIGNED", "MUST_MISS_AFTER_EDIT", "MUST_HIT_GROW",
         # 写入侧：命中量(cached)管「读」，这五条管「写」——写入量、写后不重写、写按块、档位证据、多轮增量
         "MUST_WRITE_COLD", "MUST_NO_REWRITE", "MUST_WRITE_BLOCK",
         "MUST_WRITE_1H", "MUST_WRITE_5M", "MUST_WRITE_DELTA",
                  "MUST_SWITCH_HIT", "MUST_400_NAMED", "MUST_LENIENT_WRITE", "MUST_CONC_WRITE_ONCE",
         # 流式：写入字段在流里到底给不给
         "MUST_STREAM_WRITE"}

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
    """测试项（A 粒度 / B 变体 / C 多轮 / D 非法 / E 隔离 / W 写入）→ 用例号。

    同一测试项内先排纯数字号（01、02…），再按协议标记排（C1、M1、R1…），
    这样 A 组读起来是 300 三协议 → 520 → 260 → 800 → 连打三次，而不是数字与字母交错。
    """
    body = cid.split("-", 1)[-1]
    grp = body[0]
    order = {"A": 0, "B": 1, "C": 2, "D": 3, "E": 4, "W": 5}
    tag = body[1:].lstrip("-")
    letters = "".join(ch for ch in tag[:2] if ch.isalpha())
    try:
        num = int("".join(ch for ch in tag if ch.isdigit()))
    except ValueError:
        num = 0
    return (order.get(grp, 9), letters, num, cid)


# ── 请求构造 ────────────────────────────────────────────────────────────────
def build_payload(spec: dict, case: dict, step: dict, ctx_model: str,
                  max_tokens: int = 0) -> tuple[str, dict]:
    proto = step.get("proto") or case["proto"]
    pdef = spec["protocols"][proto]
    prompts = spec["prompts"]

    prompt_key = step.get("prompt") or case.get("prompt") or "echo"
    prompt = prompts[prompt_key]
    n = case.get("prefix_chars") or int((case.get("prefix_tokens") or 0) * TOK2CH)
    if n:
        # 每例前缀带自己的编号：用例之间互不串味，否则 A 组预热的块会被 C 组当成"首轮就命中"
        head = f"【{case['id']}-{RUN_SALT}{step.get('nonce') or ''}】" + filler(n)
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

    cc = None
    for src in (case.get("patch"), step.get("patch")):
        if not src:
            continue
        base.update(json.loads(json.dumps({k: v for k, v in src.items()
                                           if k != "cache_control"}, ensure_ascii=False)))
        if "cache_control" in src:
            cc = json.loads(json.dumps(src["cache_control"], ensure_ascii=False))
    if cc is not None and proto == "messages":
        # messages 协议的缓存开关挂在 content block 上，顶层没有 prompt_cache_options
        msg = base["messages"][0]
        if isinstance(msg.get("content"), str):
            msg["content"] = [{"type": "text", "text": msg["content"]}]
        msg["content"][-1]["cache_control"] = cc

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

    if step.get("prefill"):
        # 末条 assistant 预填：有些渠道对 prefill 走不同上下文路径，缓存可能不共享
        if proto == "responses":
            cur = base.get("input")
            if isinstance(cur, str):
                base["input"] = [{"role": "user",
                                  "content": [{"type": "input_text", "text": cur}]}]
            base["input"].append({"role": "assistant", "content": [
                {"type": "output_text", "text": step["prefill"]}]})
        else:
            base.setdefault("messages", []).append(
                {"role": "assistant", "content": step["prefill"]})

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


def write_of(payload) -> int | None:
    """写入量：本次请求往缓存里新写了多少 token。

    三协议字段名不同，取值顺序按「明细字段 → 顶层字段 → cache_creation 分桶」：
      chat/responses 常见 cache_write_tokens / cache_creation_input_tokens
      messages       常见 cache_creation_input_tokens
      分桶形态       cache_creation.ephemeral_5m_input_tokens + ephemeral_1h_input_tokens
    一个都取不到就返回 None —— 不补 0，补 0 会把「不回传」误判成「没写入」。
    """
    if not isinstance(payload, dict):
        return None
    u = payload.get("usage") or {}
    det = u.get("input_tokens_details") or u.get("prompt_tokens_details") or {}
    for cand in (det.get("cache_write_tokens"), u.get("cache_write_tokens"),
                 det.get("cache_creation_input_tokens"),
                 u.get("cache_creation_input_tokens")):
        if isinstance(cand, (int, float)) and not isinstance(cand, bool):
            return int(cand)
    cc = u.get("cache_creation") or {}
    if isinstance(cc, dict) and cc:
        return int((cc.get("ephemeral_5m_input_tokens") or 0)
                   + (cc.get("ephemeral_1h_input_tokens") or 0))
    return None


def tier_of(payload) -> tuple[int, int]:
    """档位证据：5m 桶 / 1h 桶各自写了多少（1h 必须自己作证，不看等待时长）。"""
    if not isinstance(payload, dict):
        return 0, 0
    cc = (payload.get("usage") or {}).get("cache_creation") or {}
    if not isinstance(cc, dict):
        return 0, 0
    return (int(cc.get("ephemeral_5m_input_tokens") or 0),
            int(cc.get("ephemeral_1h_input_tokens") or 0))


def _usage_nodes(ev: dict) -> list[dict]:
    """流式事件里可能挂 usage 的三个位置：顶层 / response.completed.response / message_start.message。"""
    out = []
    if isinstance(ev.get("usage"), dict):
        out.append(ev["usage"])
    for key in ("response", "message"):
        node = ev.get(key)
        if isinstance(node, dict) and isinstance(node.get("usage"), dict):
            out.append(node["usage"])
    return out


def stream_write(events) -> tuple[int | None, int, int]:
    """流式里的写入量与档位证据：取最后一次出现值，分桶取最大值。"""
    write, w5m, w1h = None, 0, 0
    for ev in events:
        if not isinstance(ev, dict):
            continue
        for node in _usage_nodes(ev):
            w = write_of({"usage": node})
            if w is not None:
                write = w
            a, b = tier_of({"usage": node})
            w5m, w1h = max(w5m, a), max(w1h, b)
    return write, w5m, w1h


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
    def _one(o, i):
        parts = [f"{o.get('label') or f'#{i}'}: {o['status']}",
                 f"tok={o.get('tok')}", f"cached={o.get('cached')}"]
        if o.get("writ") is not None:
            parts.append(f"writ={o.get('writ')}")
        if o.get("w1h"):
            parts.append(f"1h={o.get('w1h')}")
        parts.append(f"{o.get('ms')}ms")
        return " ".join(parts)

    line = " ｜ ".join(_one(o, i) for i, o in enumerate(obs))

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

    if rule in ("MUST_WRITE_COLD", "MUST_STREAM_WRITE"):
        o = o0
        if o["status"] != 200:
            return "FAIL", f"首请求 {o['status']}｜{line}"
        if (o.get("cached") or 0) > 0:
            return "FAIL", f"首请求就命中 cached={o['cached']}，环境不干净｜{line}"
        w = o.get("writ")
        if w is None:
            return "RECORD", (f"未回传写入量（cache_write_tokens / cache_creation 都没有）"
                              f"｜{line}")
        if w <= 0:
            return "FAIL", f"冷写却没有写入量 writ=0（输入 {o.get('tok')} token）｜{line}"
        if w % BLOCK:
            return "RECORD", f"写入 {w} 不是 256 整数倍（写入按字符而非块）｜{line}"
        return "PASS", f"冷写写入 {w} = {w // BLOCK} × 256（输入 {o.get('tok')} token）｜{line}"

    if rule == "MUST_NO_REWRITE":
        last = obs[-1]
        if last["status"] != 200:
            return "FAIL", f"末次 {last['status']}｜{line}"
        w = last.get("writ")
        if w is None:
            return "RECORD", f"未回传写入量，无法确认是否重复计费｜{line}"
        if w > 0:
            return "FAIL", f"命中轮仍写入 {w}：重复计费｜{line}"
        if not (last.get("cached") or 0):
            return "RECORD", f"写入 0 但也没命中 cached=0：这一轮既没读也没写｜{line}"
        return "PASS", f"命中 cached={last.get('cached')} 且写入 0（不重复计费）｜{line}"

    if rule == "MUST_WRITE_BLOCK":
        last = obs[-1]
        if last["status"] != 200:
            return "FAIL", f"末次 {last['status']}｜{line}"
        w = last.get("writ")
        if w is None:
            return "RECORD", f"未回传写入量｜{line}"
        if w <= 0:
            return "RECORD", f"写入 0（该轮可能纯命中，按计划应写入）｜{line}"
        if w % BLOCK:
            return "RECORD", f"写入 {w} 不是 256 整数倍：写入粒度不是 256｜{line}"
        return "PASS", f"写入 {w} = {w // BLOCK} × 256（输入 {last.get('tok')} token）｜{line}"

    if rule == "MUST_WRITE_1H":
        last = obs[-1]
        if last["status"] != 200:
            return "FAIL", f"末次 {last['status']}｜{line}"
        w1h, w5m = int(last.get("w1h") or 0), int(last.get("w5m") or 0)
        if w1h > 0:
            return "PASS", f"1h 桶写入 {w1h}（档位自证成立）｜{line}"
        if w5m > 0:
            return "FAIL", (f"要 1h 却写进 5m 桶 {w5m}：档位被静默降级｜{line}")
        return "RECORD", f"5m/1h 分桶都没回传，取不到档位证据｜{line}"

    if rule == "MUST_WRITE_5M":
        last = obs[-1]
        if last["status"] != 200:
            return "FAIL", f"末次 {last['status']}｜{line}"
        w1h, w5m = int(last.get("w1h") or 0), int(last.get("w5m") or 0)
        if w5m > 0 and w1h == 0:
            return "PASS", f"5m 桶写入 {w5m}，1h 桶 0｜{line}"
        if w1h > 0:
            return "RECORD", f"要 5m 却写进 1h 桶 {w1h}｜{line}"
        return "RECORD", f"分桶没回传，取不到档位证据｜{line}"

    if rule == "MUST_WRITE_DELTA":
        last = obs[-1]
        if last["status"] != 200:
            return "FAIL", f"末次 {last['status']}｜{line}"
        w, tok = last.get("writ"), last.get("tok") or 0
        if w is None:
            return "RECORD", f"未回传写入量｜{line}"
        if w <= 0:
            return "RECORD", f"末轮写入 0（纯命中，测不到增量写入）｜{line}"
        if tok and w >= tok:
            return "RECORD", f"写入 {w} ≥ 输入 {tok}：整段重写，没走增量｜{line}"
        return "PASS", f"增量写入 {w} < 输入 {tok}（只写新增部分）｜{line}"

    if rule == "MUST_SWITCH_HIT":
        last = obs[-1]
        if last["status"] != 200:
            return "FAIL", f"切档后 {last['status']}｜{line}"
        if not (last.get("cached") or 0):
            return "FAIL", f"切到 1h 后 cached=0：既有块没被复用｜{line}"
        w = last.get("writ")
        if w is None:
            return "RECORD", f"命中 cached={last.get('cached')} 但未回传写入量，无法确认是否重写｜{line}"
        if w > 0:
            return "FAIL", f"切档后命中 {last.get('cached')} 却又写 {w}：整段重写｜{line}"
        return "PASS", f"切档后命中 cached={last.get('cached')} 且写入 0｜{line}"

    if rule == "MUST_400_NAMED":
        bad = [f"{o['label']}→{o['status']}" for o in obs if o["status"] not in (400, 422)]
        if bad:
            return "FAIL", f"非法缓存参数被放行：{'、'.join(bad)}（应 400）｜{line}"
        unnamed = [o["label"] for o in obs
                   if not any(k in str(o.get("text") or "") for k in ("ttl", "mode", "cache"))]
        if len(unnamed) == len(obs):
            return "RECORD", f"全部 400 但错误信息没点名 ttl/mode｜{line}"
        return "PASS", f"{len(obs)} 个非法值全部 400{'，点名缺失：' + '、'.join(unnamed) if unnamed else ''}｜{line}"

    if rule == "MUST_LENIENT_WRITE":
        bad = [f"{o['label']}→{o['status']}" for o in obs if o["status"] != 200]
        if bad:
            return "FAIL", f"宽容值被拒：{'、'.join(bad)}（应 200 降级处理）｜{line}"
        w = obs[-1].get("writ")
        if w is None:
            return "RECORD", f"全部 200 但未回传写入量｜{line}"
        if w <= 0:
            return "RECORD", f"全部 200 但末轮写入 0，测不到降级后是否仍写｜{line}"
        return "PASS", f"{len(obs)} 个边界值全部 200，末轮仍写入 {w}（降级后照常写）｜{line}"
    if rule == "MUST_CONC_WRITE_ONCE":
        first, last = obs[0], obs[-1]
        n = first.get("n") or 1
        if n < 2:
            return "FAIL", f"第一步没有并发（n={n}），测不到抢占｜{line}"
        bad = [s for s in (first.get("samples") or []) if s.get("status") != 200]
        if bad:
            return "FAIL", f"{n} 路并发冷写有 {len(bad)} 路非 200｜{line}"
        wn = first.get("writeN") or 0
        if wn == 0:
            return "FAIL", f"{n} 路并发冷写没有任何一路写入（缓存根本没开？）｜{line}"
        if (last.get("writeN") or 0) > 0:
            return "FAIL", (f"{n} 路并发：冷写 {wn} 份，但末轮仍写入 "
                            f"{last['writeN']} 路（命中轮重复计费）｜{line}")
        if wn > 1:
            return "RECORD", (f"{n} 路并发冷写写成 {wn} 份（共享前缀被拆分，"
                              f"按官方应只有 1 份）｜{line}")
        return "PASS", (f"{n} 路并发冷写只落 1 份，其余 {n - 1} 路命中；"
                        f"末轮 {n} 路全部命中且不再写｜{line}")    # RECORD：能跑就给记录，5xx 仍算记录（基础设施问题不该判渠道违规）
    codes = sorted({o["status"] for o in obs})
    extra = ""
    if any(500 <= c < 600 for c in codes):
        extra = " ⚠5xx "
    seen_c = [o.get("cached") for o in obs if o.get("cached") is not None]
    return "RECORD", f"status={codes} cached={seen_c if seen_c else '—'}{extra}｜{line}"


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
    proto = step.get("proto") or case["proto"]
    t0 = time.time()
    if case.get("stream"):
        if proto == "chat":
            payload.setdefault("stream_options", {"include_usage": True})
        payload["stream"] = True
        events, meta = C.stream_sse(ctx, path, payload, max_events=6000)
        cached, text, tok = stream_cached(events)
        write, w5m, w1h = stream_write(events)
        status = meta.get("status") or 0
        ms = int((time.time() - t0) * 1000)
        raw = text
    else:
        status, body = C.post_json(ctx, path, payload, timeout)
        ms = int((time.time() - t0) * 1000)
        cached = cached_of(body, proto)
        tok = tokens_of(body, proto)
        write = write_of(body)
        w5m, w1h = tier_of(body)
        text = text_of(body, proto)
        raw = text if status == 200 else str(body)[:220]
    o.update(status=status, cached=cached, tok=tok, ms=ms, text=raw, writ=write,
             w5m=w5m, w1h=w1h,
             req_bytes=len(json.dumps(payload, ensure_ascii=False)),
             hdr=dict(C.LAST_HEADERS), payload=payload)
    if case.get("stream"):
        o["resp"] = {"stream": True, "usage_event": _usage_event(events), "text": raw}
    else:
        o["resp"] = body
    return o


def _usage_event(events: list) -> dict:
    """从 SSE 事件里摘出带 usage 的那条，报告里当响应体证据用。"""
    for e in reversed(events):
        if not isinstance(e, dict):
            continue
        if e.get("usage") or (e.get("type") == "response.completed"):
            if e.get("type") == "response.completed":
                return {"type": "response.completed", "response": e.get("response")}
            return {k: v for k, v in e.items() if k in ("type", "usage", "choices", "message")}
    return {}


def run_step_concurrent(ctx: C.Ctx, spec: dict, case: dict, step: dict, timeout: int,
                        max_tokens: int, n: int) -> dict:
    """同一步并发打 n 路（旧脚本的 conc=8）：验证「并发冷写只写一份」。"""
    from concurrent.futures import ThreadPoolExecutor

    with ThreadPoolExecutor(max_workers=n) as ex:
        futs = [ex.submit(run_step, ctx, spec, case, dict(step), timeout, max_tokens)
                for _ in range(n)]
        samples = []
        for f in futs:
            try:
                samples.append(f.result())
            except Exception as e:                      # 单路失败不拖垮整组
                samples.append({"label": step.get("label"), "status": 0,
                                "err": f"{type(e).__name__}: {e}", "ms": 0})

    ok = [s for s in samples if s.get("status") == 200]
    writes = [s.get("writ") or 0 for s in samples]
    reads = [s.get("cached") or 0 for s in samples]
    o = dict(step)
    o.update(status=(200 if ok else samples[0].get("status", 0)),
             n=n, samples=samples,
             writeN=sum(1 for w in writes if w > 0),
             readN=sum(1 for r in reads if r > 0),
             writ=max(writes or [0]), cached=max(reads or [0]),
             w5m=max([s.get("w5m") or 0 for s in samples] or [0]),
             w1h=max([s.get("w1h") or 0 for s in samples] or [0]),
             tok=max([s.get("tok") or 0 for s in samples] or [0]),
             ms=max([s.get("ms") or 0 for s in samples] or [0]),
             text=" ｜ ".join(f"{s.get('status')}/写{s.get('writ')}/读{s.get('cached')}"
                              for s in samples))
    return o

def run_case(ctx: C.Ctx, spec: dict, case: dict, timeout: int,
             max_tokens: int = 0) -> tuple[str, str, list]:
    steps = case.get("steps") or [{"label": "one"}]
    obs = []
    try:
        for st in steps:
            n = int(st.get("conc") or 1)
            if n > 1:
                o = run_step_concurrent(ctx, spec, case, st, timeout, max_tokens, n)
            else:
                o = run_step(ctx, spec, case, st, timeout, max_tokens)
            obs.append(o)
            o.setdefault("hdr", dict(C.LAST_HEADERS))    # 关键响应头，报告里要贴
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
                         "MUST_HIT_GROW", "MUST_NO_REWRITE", "MUST_WRITE_DELTA",
                         "MUST_CONC_WRITE_ONCE") \
                and len(c.get("steps") or []) < 2:
            fails.append(f"{c['id']} 命中类判据必须至少两步")
        if c["rule"] in ("MUST_CACHE_HIT", "MUST_BLOCK_256", "MUST_BLOCK_ALIGNED",
                         "MUST_MISS_AFTER_EDIT", "MUST_HIT_GROW", "MUST_CONC_WRITE_ONCE") \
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
        # 写入侧：写入量 / 不回传 / 不按块 / 重复计费
        ("MUST_WRITE_COLD", [{"status": 200, "cached": 0, "tok": 460, "writ": 256, "ms": 1}], "PASS"),
        ("MUST_WRITE_COLD", [{"status": 200, "cached": 0, "tok": 460, "writ": 300, "ms": 1}], "RECORD"),
        ("MUST_WRITE_COLD", [{"status": 200, "cached": 0, "tok": 460, "writ": 0, "ms": 1}], "FAIL"),
        ("MUST_WRITE_COLD", [{"status": 200, "cached": 0, "tok": 460, "writ": None, "ms": 1}], "RECORD"),
        ("MUST_WRITE_COLD", [{"status": 200, "cached": 256, "tok": 460, "writ": 256, "ms": 1}], "FAIL"),
        ("MUST_STREAM_WRITE", [{"status": 200, "cached": 0, "tok": 460, "writ": 512, "ms": 1}], "PASS"),
        ("MUST_STREAM_WRITE", [{"status": 200, "cached": 0, "tok": 460, "writ": None, "ms": 1}], "RECORD"),
        ("MUST_NO_REWRITE", [{"status": 200, "cached": 0, "writ": 256, "ms": 1},
                             {"status": 200, "cached": 256, "writ": 0, "ms": 1}], "PASS"),
        ("MUST_NO_REWRITE", [{"status": 200, "cached": 0, "writ": 256, "ms": 1},
                             {"status": 200, "cached": 256, "writ": 256, "ms": 1}], "FAIL"),
        ("MUST_WRITE_BLOCK", [{"status": 200, "cached": 0, "writ": 512, "tok": 600, "ms": 1}], "PASS"),
        ("MUST_WRITE_BLOCK", [{"status": 200, "cached": 0, "writ": 600, "tok": 600, "ms": 1}], "RECORD"),
        # 档位证据：1h 自证 / 被静默降级 / 取不到证据
        ("MUST_WRITE_1H", [{"status": 200, "w1h": 512, "w5m": 0, "ms": 1}], "PASS"),
        ("MUST_WRITE_1H", [{"status": 200, "w1h": 0, "w5m": 512, "ms": 1}], "FAIL"),
        ("MUST_WRITE_1H", [{"status": 200, "w1h": 0, "w5m": 0, "ms": 1}], "RECORD"),
        ("MUST_WRITE_5M", [{"status": 200, "w1h": 0, "w5m": 512, "ms": 1}], "PASS"),
        ("MUST_WRITE_5M", [{"status": 200, "w1h": 512, "w5m": 0, "ms": 1}], "RECORD"),
        # 多轮增量：只写新增 vs 整段重写
        ("MUST_WRITE_DELTA", [{"status": 200, "cached": 0, "writ": 256, "tok": 460, "ms": 1},
                              {"status": 200, "cached": 256, "writ": 256, "tok": 700, "ms": 1}], "PASS"),
        ("MUST_WRITE_DELTA", [{"status": 200, "cached": 0, "writ": 256, "tok": 460, "ms": 1},
                              {"status": 200, "cached": 256, "writ": 700, "tok": 700, "ms": 1}], "RECORD"),
        # 并发抢写：8 路冷写只该落 1 份；命中轮不许再写
        ("MUST_CONC_WRITE_ONCE", [{"status": 200, "n": 8, "writeN": 1, "samples": [{"status": 200}] * 8},
                                  {"status": 200, "n": 8, "writeN": 0}], "PASS"),
        ("MUST_CONC_WRITE_ONCE", [{"status": 200, "n": 8, "writeN": 3, "samples": [{"status": 200}] * 8},
                                  {"status": 200, "n": 8, "writeN": 0}], "RECORD"),
        ("MUST_CONC_WRITE_ONCE", [{"status": 200, "n": 8, "writeN": 1, "samples": [{"status": 200}] * 8},
                                  {"status": 200, "n": 8, "writeN": 2}], "FAIL"),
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
            rec["obs"] = [{k: o.get(k) for k in ("label", "status", "cached", "tok",
                                                 "writ", "w5m", "w1h", "ms", "req_bytes",
                                                 "n", "writeN", "readN", "hdr",
                                                 "payload", "resp")}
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






