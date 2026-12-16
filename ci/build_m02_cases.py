# -*- coding: utf-8 -*-
"""生成模块 02（上下文缓存）用例表 → ci/cases/m02_cache.json

设计原则（按用户口径重排）：
  A 粒度：三协议在 ~300 token 输入下，看 cached 是否正好 256、有没有小块（非 256 倍数）
  B 变体：只动后缀该命中；动前段/中部/头部该失效；换采样参数、tools、模型的影响
  C 多轮：会话历史累积时 cached 是否单调增长；改历史是否整体失效
  D 非法：mode/ttl 非官方取值、breakpoint 两处注入、类型错
  E 隔离：换模型不串味；官方无手动清除/枚举接口

token → 字符按 1 token ≈ 1.5 个汉字折算（真实值从响应的 prompt_tokens 读，报告里会显示）。
重新生成：python ci/build_m02_cases.py
"""
import io
import json
from pathlib import Path

OUT = Path(__file__).resolve().parent / "cases" / "m02_cache.json"

TOK2CH = 1.5  # 1 token ≈ 1.5 汉字；400 字 ≈ 270 token，偏保守，够跨过 256 一块

PROMPTS = {
    "echo": "请用一句话确认收到这段上下文，并说出里面最后一个数字。",
    "algo": "9.9 和 9.11 哪个大？先简短推理，再给结论。",
    "json": "只输出 JSON：{\"city\":\"杭州\",\"temp_c\":21}，不要任何解释。",
    "tool": "3.3 和 9.9 哪个大？用 compare_numbers 工具比一比，再告诉我结论。",
    "short": "答案是？",
}

PROTOCOLS = {
    "chat": {"path": "/chat/completions",
             "base": {"messages": [{"role": "user", "content": "{{prompt}}"}]}},
    "responses": {"path": "/responses", "base": {"input": "{{prompt}}"}},
    "messages": {"path": "/messages",
                 "base": {"max_tokens": 512,
                          "messages": [{"role": "user", "content": "{{prompt}}"}]}},
}

TOOLS = [{
    "type": "function",
    "function": {
        "name": "compare_numbers",
        "description": "比较两个数字的大小",
        "parameters": {"type": "object",
                       "properties": {"a": {"type": "number"}, "b": {"type": "number"}},
                       "required": ["a", "b"]},
    },
}]

CASES = []


def case(cid, proto, level, rule, title, steps, **kw):
    c = {"id": cid, "proto": proto, "model": kw.pop("model", "all"), "level": level,
         "rule": rule, "title": title, "steps": steps}
    c.update(kw)
    CASES.append(c)


TWO = [{"label": "write", "note": "首次写入（不该命中）"},
       {"label": "hit", "note": "第二次读缓存"}]
THREE = TWO + [{"label": "hit2", "note": "第三次"}]

# ── A 粒度：三协议 × ~300 token，看是不是 256 一块、有没有小块 ─────────────────
for proto, tag in (("chat", "C"), ("responses", "R"), ("messages", "M")):
    case(f"M02-A-{tag}1", proto, "P0", "MUST_COLD_MISS",
         f"{proto} 300 token 首次请求：不该命中", [TWO[0]], prefix_tokens=300)
    case(f"M02-A-{tag}2", proto, "P0", "MUST_BLOCK_256",
         f"{proto} 300 token 第二次：cached 应正好 256（一块）", TWO, prefix_tokens=300)

case("M02-A-C3", "chat", "P1", "MUST_BLOCK_ALIGNED",
     "Chat 520 token 第二次：多块时必须 256 整数倍", TWO, prefix_tokens=520)
case("M02-A-C4", "chat", "P1", "RECORD",
     "Chat 260 token 第二次：刚过一块边界，命中多少", TWO, prefix_tokens=260)
case("M02-A-C5", "chat", "P1", "MUST_BLOCK_ALIGNED",
     "Chat 800 token 第二次：三块左右是否仍 256 对齐", TWO, prefix_tokens=800)
case("M02-A-C6", "chat", "P2", "MUST_BLOCK_ALIGNED",
     "Chat 300 token 连打三次：命中值应稳定不变", THREE, prefix_tokens=300)
case("M02-A-R3", "responses", "P1", "MUST_BLOCK_ALIGNED",
     "Responses 520 token 第二次：块对齐", TWO, prefix_tokens=520)
case("M02-A-M3", "messages", "P1", "MUST_BLOCK_ALIGNED",
     "Messages 520 token 第二次：块对齐", TWO, prefix_tokens=520)

# ── B 变体：只动后缀该命中；动前段/中部/头部该失效 ───────────────────────────
case("M02-B01", "chat", "P0", "MUST_CACHE_HIT",
     "Chat 前缀不动、只换问题（后缀变）：应命中",
     [{"label": "write", "prompt": "echo"}, {"label": "hit", "prompt": "algo"}],
     prefix_tokens=300)
case("M02-B02", "chat", "P0", "MUST_CACHE_HIT",
     "Chat 前缀不动、尾部追加一句：旧前缀仍应命中",
     [{"label": "write"}, {"label": "hit", "append_user": "补充：只需要回答数字。"}],
     prefix_tokens=300)
case("M02-B03", "chat", "P0", "MUST_MISS_AFTER_EDIT",
     "Chat 改写前缀中部：缓存应整体失效",
     [{"label": "write"}, {"label": "hit", "mutate_middle": True}], prefix_tokens=300)
case("M02-B04", "chat", "P0", "MUST_MISS_AFTER_EDIT",
     "Chat 改写前缀首字符：缓存应整体失效",
     [{"label": "write"}, {"label": "hit", "mutate_head": True}], prefix_tokens=300)
case("M02-B05", "chat", "P1", "MUST_CACHE_HIT",
     "Chat 只改 max_tokens：前缀命中不受影响",
     [{"label": "write"}, {"label": "hit", "patch": {"max_tokens": 128}}], prefix_tokens=300)
case("M02-B06", "chat", "P1", "RECORD",
     "Chat 只改 temperature：是否仍命中",
     [{"label": "write"}, {"label": "hit", "patch": {"temperature": 0.9}}], prefix_tokens=300)
case("M02-B07", "chat", "P1", "RECORD",
     "Chat 前缀之后再插 system：命中是否受影响",
     [{"label": "write"}, {"label": "hit", "append_system": "回答要简短。"}], prefix_tokens=300)
case("M02-B08", "chat", "P1", "RECORD",
     "Chat 同前缀但 tools 定义不同：缓存是否失效",
     [{"label": "write"}, {"label": "hit", "patch": {"tools": TOOLS}}], prefix_tokens=300)
case("M02-B09", "chat", "P1", "RECORD",
     "Chat 同前缀换模型（k3.1-pro → k3）：缓存不应串味",
     [{"label": "write"}, {"label": "hit", "model": "kimi-k3"}], prefix_tokens=300)
case("M02-B10", "responses", "P0", "MUST_CACHE_HIT",
     "Responses 前缀不动、只换问题：应命中",
     [{"label": "write", "prompt": "echo"}, {"label": "hit", "prompt": "algo"}],
     prefix_tokens=300)
case("M02-B11", "messages", "P0", "MUST_CACHE_HIT",
     "Messages 前缀不动、只换问题：应命中",
     [{"label": "write", "prompt": "echo"}, {"label": "hit", "prompt": "algo"}],
     prefix_tokens=300)
case("M02-B12", "chat", "P1", "MUST_CACHE_HIT",
     "Chat 流式第二次：流式也要有缓存记账", TWO, prefix_tokens=300, stream=True)
case("M02-B13", "messages", "P1", "RECORD",
     "Messages 流式第二次：记账字段给不给", TWO, prefix_tokens=300, stream=True)
case("M02-B14", "chat", "P1", "RECORD",
     "Chat 前缀内含图片（base64）：多模态下是否仍命中", TWO, prefix_tokens=300,
     patch={"vision_placeholder": True})

# ── C 多轮：历史累积后 cached 应单调增长；改历史应整体失效 ──────────────────
GROW4 = [{"label": "r1", "note": "第 1 轮"},
         {"label": "r2", "append_history": True, "note": "第 2 轮（带上一轮回答）"},
         {"label": "r3", "append_history": True, "note": "第 3 轮"},
         {"label": "r4", "append_history": True, "note": "第 4 轮"}]
case("M02-C01", "chat", "P0", "MUST_HIT_GROW",
     "Chat 连续 4 轮：cached 应逐轮不降且 >0", GROW4, prefix_tokens=300)
case("M02-C02", "responses", "P0", "MUST_HIT_GROW",
     "Responses 连续 3 轮：cached 应逐轮不降", GROW4[:3], prefix_tokens=300)
case("M02-C03", "messages", "P0", "MUST_HIT_GROW",
     "Messages 连续 3 轮：cached 应逐轮不降", GROW4[:3], prefix_tokens=300)
case("M02-C04", "chat", "P1", "MUST_MISS_AFTER_EDIT",
     "多轮后改写前缀中部：整段历史失效",
     GROW4[:2] + [{"label": "r3", "append_history": True, "mutate_middle": True}],
     prefix_tokens=300)
case("M02-C05", "chat", "P1", "MUST_CACHE_HIT",
     "多轮后只换最后一句问题：历史前缀仍命中",
     GROW4[:3] + [{"label": "r4", "prompt": "algo"}], prefix_tokens=300)
case("M02-C06", "chat", "P2", "RECORD",
     "多轮 + 流式：记账在流里是否完整", GROW4[:3], prefix_tokens=300, stream=True)

# ── D 非法参数：官方只认 mode=implicit、ttl=5m|1h，breakpoint 未实现 ──────────
for cid, title, patch, rule, lv in [
    ("D01", "ttl=30m 小写档位：官方基线是降级接受（大写 30M 才算严格拒绝）", {"prompt_cache_options": {"mode": "implicit", "ttl": "30m"}}, "MUST_200", "P1"),
    ("D02", "ttl=2h 超上限：必须拒", {"prompt_cache_options": {"mode": "implicit", "ttl": "2h"}}, "MUST_400", "P0"),
    ("D03", "ttl=300（数字）：类型错必须拒", {"prompt_cache_options": {"mode": "implicit", "ttl": 300}}, "MUST_400", "P0"),
    ("D04", "mode=explicit：官方只有 implicit，必须拒", {"prompt_cache_options": {"mode": "explicit"}}, "MUST_400", "P0"),
    ("D05", "mode=manual 非官方取值：必须拒", {"prompt_cache_options": {"mode": "manual"}}, "MUST_400", "P0"),
    ("D06", "prompt_cache_breakpoint 顶层：未实现参数必须拒", {"prompt_cache_breakpoint": True}, "MUST_400", "P0"),
    ("D08", "prompt_cache_options 传字符串：类型错必须拒", {"prompt_cache_options": "implicit"}, "MUST_400", "P1"),
    ("D11", "ttl=5m 合法档位：必须接受", {"prompt_cache_options": {"mode": "implicit", "ttl": "5m"}}, "MUST_200", "P0"),
    ("D12", "ttl=1h 合法档位：必须接受", {"prompt_cache_options": {"mode": "implicit", "ttl": "1h"}}, "MUST_200", "P0"),
    ("D13", "mode=implicit 显式传：必须接受", {"prompt_cache_options": {"mode": "implicit"}}, "MUST_200", "P0"),
    ("D09", "mode=Implicit 大小写：宽松还是严格", {"prompt_cache_options": {"mode": "Implicit"}}, "RECORD", "P2"),
    ("D10", "ttl=5M 大小写：宽松还是严格", {"prompt_cache_options": {"mode": "implicit", "ttl": "5M"}}, "RECORD", "P2"),
]:
    case(f"M02-{cid}", "chat", lv, rule, f"Chat {title}", [{"label": "one"}], patch=patch)

case("M02-D07", "messages", "P1", "MUST_200",
     "Messages 内容块带 cache_control:ephemeral：官方基线是接受（不是拒）",
     [{"label": "one"}], prefix_tokens=300,
     patch={"cache_control": {"type": "ephemeral"}})

# ── E 隔离与清除 ────────────────────────────────────────────────────────────
case("M02-E01", "chat", "P2", "RECORD",
     "DELETE /caches：官方无手动清除接口",
     [{"label": "one", "note": "直接打这个不存在的接口"}],
     http={"method": "DELETE", "path": "/caches"})
case("M02-E02", "chat", "P2", "RECORD",
     "GET /caches：官方无缓存枚举接口",
     [{"label": "one"}], http={"method": "GET", "path": "/caches"})
case("M02-E03", "responses", "P1", "RECORD",
     "Responses 同前缀不同 max_output_tokens：是否仍命中",
     [{"label": "write"}, {"label": "hit", "patch": {"max_output_tokens": 128}}],
     prefix_tokens=300)
case("M02-E04", "chat", "P1", "RECORD",
     "Chat 前缀后追加 json_schema 约束：缓存是否失效",
     [{"label": "write"},
      {"label": "hit", "patch": {"response_format": {"type": "json_object"}}}],
     prefix_tokens=300)


# ── W 写入：按「缓存写入功能测试脚本」的方法做 6 例 × 3 协议 × 流式/非流式矩阵 ──
# 旧脚本 CACHE-WRITE-01..06 的口径：主干（冷写→热读→复读）、1h 档位自证、5m→1h 切档、
# 严格拒绝非法 ttl/mode（400 且点名字段）、宽容降级（200 且仍有写入）、多轮只写增量。
PCO_5M = {"prompt_cache_options": {"mode": "implicit", "ttl": "5m"}}
PCO_1H = {"prompt_cache_options": {"mode": "implicit", "ttl": "1h"}}


def w_patch(proto: str, ttl=None, mode: str | None = "implicit", given=True) -> dict:
    """messages 走 content block 的 cache_control，另两协议走顶层 prompt_cache_options。"""
    if proto == "messages":
        cc = {"type": "ephemeral"}
        if given:
            if ttl is not None:
                cc["ttl"] = ttl
            if mode is not None:
                cc["mode"] = mode
        return {"cache_control": cc}
    pco = {}
    if mode is not None:
        pco["mode"] = mode
    if given and ttl is not None:
        pco["ttl"] = ttl
    return {"prompt_cache_options": pco}


BULK = "追加材料：" + "数据" * 400
for proto, tag in (("chat", "C"), ("messages", "M"), ("responses", "R")):
    for stream in (False, True):
        sfx = f"{tag}{'S' if stream else 'N'}"       # C-N / C-S / M-N / M-S / R-N / R-S
        kind = "流式" if stream else "非流式"
        st = {"stream": True} if stream else {}

        # W1 主干：冷写 → 热读 → 复读（命中轮不得再写入）
        case(f"M02-W-01-{sfx}", proto, "P0", "MUST_NO_REWRITE",
             f"{proto} {kind} 主干：冷写 → 热读 → 复读，命中轮不该再写入",
             [dict(label="write", **st), dict(label="read", **st),
              dict(label="reread", **st)],
             prefix_tokens=300, patch=w_patch(proto, "5m"))

        # W2 1h 档位：必须由 1h 桶自己作证
        case(f"M02-W-02-{sfx}", proto, "P0", "MUST_WRITE_1H",
             f"{proto} {kind} ttl=1h：1h 桶必须自己作证（不看等待时长）",
             [dict(label="write1h", **st)], prefix_tokens=300,
             patch=w_patch(proto, "1h"))

        # W3 切档：5m 写过之后再要 1h，只该命中、不该重写
        case(f"M02-W-03-{sfx}", proto, "P1", "MUST_SWITCH_HIT",
             f"{proto} {kind} 档位切换 5m→1h：只命中不重写",
             [dict(label="write5m", **st, patch=w_patch(proto, "5m")),
              dict(label="switch1h", **st, patch=w_patch(proto, "1h"))],
             prefix_tokens=300)

        # W6 多轮增量：第二轮只写新增部分
        case(f"M02-W-06-{sfx}", proto, "P1", "MUST_WRITE_DELTA",
             f"{proto} {kind} 多轮增量：第二轮只写新增部分，不该整段重写",
             [dict(label="r1", **st),
              dict(label="r2", **st, append_history=True, append_user=BULK)],
             prefix_tokens=300, patch=w_patch(proto, "5m"))

    # W4 严格拒绝（chat / responses：顶层 prompt_cache_options 是严格的）
    if proto in ("chat", "responses"):
        for stream in (False, True):
            sfx = f"{tag}{'S' if stream else 'N'}"
            kind = "流式" if stream else "非流式"
            st = {"stream": True} if stream else {}
            case(f"M02-W-04-{sfx}", proto, "P0", "MUST_400_NAMED",
                 f"{proto} {kind} 严格拒绝：ttl=1H / mode=123 / ttl=300 / mode=readonly",
                 [dict(label="ttl=1H", **st, patch=w_patch(proto, "1H")),
                  dict(label="mode=123", **st, patch=w_patch(proto, None, 123)),
                  dict(label="ttl=300", **st, patch=w_patch(proto, 300)),
                  dict(label="mode=readonly", **st, patch=w_patch(proto, "5m", "readonly"))],
                 prefix_tokens=300)

            # W5 宽容降级：空串 / 30m / mode=null / ttl=null，都应 200 且照常写入
            case(f"M02-W-05-{sfx}", proto, "P1", "MUST_LENIENT_WRITE",
                 f"{proto} {kind} 宽容降级：ttl=\"\" / 30m / mode=null / ttl=null，都应接受并写入",
                 [dict(label="ttl=\"\"", **st, nonce="a", patch=w_patch(proto, "")),
                  dict(label="ttl=30m", **st, nonce="b", patch=w_patch(proto, "30m")),
                  dict(label="mode=null", **st, nonce="c",
                       patch={"prompt_cache_options": {"mode": None}}),
                  dict(label="ttl=null", **st, nonce="d",
                       patch={"prompt_cache_options": {"ttl": None}})],
                 prefix_tokens=300)

    # W7 messages 侧：cache_control 非法值官方静默吞掉，仍应 200 且照常写入
    if proto == "messages":
        for stream in (False, True):
            sfx = f"{tag}{'S' if stream else 'N'}"
            kind = "流式" if stream else "非流式"
            st = {"stream": True} if stream else {}
            case(f"M02-W-07-{sfx}", proto, "P1", "MUST_LENIENT_WRITE",
                 f"messages {kind} cache_control 非法值：type=readonly / ttl=30M 应静默接受",
                 [dict(label="type=readonly", **st, nonce="a",
                       patch={"cache_control": {"type": "readonly", "ttl": "5m"}}),
                  dict(label="ttl=30M", **st, nonce="b",
                       patch={"cache_control": {"type": "ephemeral", "ttl": "30M"}})],
                 prefix_tokens=300)

# W8 并发抢写（旧脚本 CACHE-WRITE-01 的 conc=8）：8 路同时冷写只该落 1 份
    case(f"M02-W-08-{tag}N", proto, "P0", "MUST_CONC_WRITE_ONCE",
         f"{proto} 非流式 8 路并发抢写：冷写只落 1 份，命中轮不再写",
         [dict(label="cold8", conc=8), dict(label="hit8", conc=8)],
         prefix_tokens=300, patch=w_patch(proto, "5m"))

# ── F 补充项：跨协议共享 / 错误不污染 / 块边界三点 / prefill / effort 不串味 ────
case("M02-F01", "chat", "P0", "RECORD",
     "Chat 写入后，Messages 打同前缀是否命中（跨协议是否共享缓存池）",
     [dict(label="chat 冷写"), dict(label="messages 读", proto="messages")],
     prefix_tokens=300, patch=w_patch("chat", "5m"))

case("M02-F02", "chat", "P0", "RECORD",
     "Chat 写入后，Responses 打同前缀是否命中",
     [dict(label="chat 冷写"), dict(label="responses 读", proto="responses")],
     prefix_tokens=300, patch=w_patch("chat", "5m"))

case("M02-F03", "chat", "P1", "RECORD",
     "400 之后同前缀是否仍能正常写入并命中（错误请求不该污染缓存）",
     [dict(label="bad 400", patch={"prompt_cache_options": {"mode": "explicit"}}),
      dict(label="冷写"), dict(label="命中")],
     prefix_tokens=300)

for tokn in (255, 256, 257):
    case(f"M02-F05-{tokn}", "chat", "P1", "MUST_BLOCK_ALIGNED",
         f"边界三点：{tokn} token 前缀的写入量（看是否凑整到 256）",
         [dict(label="写"), dict(label="读")], prefix_tokens=tokn)

case("M02-F06", "chat", "P2", "RECORD",
     "末条 assistant 预填（prefill）下缓存是否仍命中",
     [dict(label="写"), dict(label="读", prefill="好的，")], prefix_tokens=300)

case("M02-F07", "chat", "P1", "RECORD",
     "同文本不同 reasoning_effort：缓存是否串味（low 写 → high 读）",
     [dict(label="low 写", patch={"reasoning_effort": "low"}),
      dict(label="high 读", patch={"reasoning_effort": "high"})],
     prefix_tokens=300)


def main() -> int:
    spec = {
        "_comment": "模块 02 上下文缓存用例表。生成器 ci/build_m02_cases.py，勿手改。"
                    "prefix_tokens 会被折算成字符（1 token ≈ 1.5 汉字），真实 prompt_tokens 以响应为准。",
        "version": 3,
        "generated": "2026-12-15",
        "prompts": PROMPTS,
        "protocols": PROTOCOLS,
        "tools": TOOLS,
        "cases": CASES,
    }
    OUT.parent.mkdir(parents=True, exist_ok=True)
    io.open(OUT, "w", encoding="utf-8", newline="\n").write(
        json.dumps(spec, ensure_ascii=False, indent=1) + "\n")
    reqs = sum(len(c.get("steps") or [{}]) for c in CASES)
    per = {}
    for c in CASES:
        per[c["id"].split("-")[1][0]] = per.get(c["id"].split("-")[1][0], 0) + 1
    print(f"{OUT}  用例 {len(CASES)} 条 / 请求 {reqs} 条  分组 {per}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())




