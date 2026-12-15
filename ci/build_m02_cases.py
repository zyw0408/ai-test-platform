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
    ("D01", "ttl=30m 非官方档位：必须拒", {"prompt_cache_options": {"mode": "implicit", "ttl": "30m"}}, "MUST_400", "P0"),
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

case("M02-D07", "messages", "P1", "MUST_400",
     "Messages 消息体内带 breakpoint：应拒",
     [{"label": "one"}],
     patch={"messages": [{"role": "user", "content": [
         {"type": "text", "text": "{{prompt}}", "cache_control": {"type": "ephemeral"}}]}]})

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


# ── W 写入：命中量(cached)管读，这一组管「写」 ──────────────────────────────
# 官方 256 一块：写入量也应落在 256 的整数倍上；命中轮不该再产生写入（否则重复计费）；
# 要 1h 必须由 1h 桶自己作证，不能靠「等 330s 还能命中」推断。
PCO_5M = {"prompt_cache_options": {"mode": "implicit", "ttl": "5m"}}
PCO_1H = {"prompt_cache_options": {"mode": "implicit", "ttl": "1h"}}

for proto, tag in (("chat", "C"), ("responses", "R"), ("messages", "M")):
    case(f"M02-W-{tag}1", proto, "P0", "MUST_WRITE_COLD",
         f"{proto} 非流式 300 token：冷写要有写入量", [TWO[0]],
         prefix_tokens=300, patch=PCO_5M)
    case(f"M02-W-{tag}2", proto, "P0", "MUST_STREAM_WRITE",
         f"{proto} 流式 300 token：流里是否回传写入量", [TWO[0]],
         prefix_tokens=300, patch=PCO_5M, stream=True)

case("M02-W-C3", "chat", "P1", "MUST_WRITE_BLOCK",
     "Chat 520 token 冷写：写入量应 512（两块）", [TWO[0]], prefix_tokens=520, patch=PCO_5M)
case("M02-W-C4", "chat", "P1", "MUST_WRITE_BLOCK",
     "Chat 260 token 冷写：零头不该写进去，应为 256", [TWO[0]], prefix_tokens=260, patch=PCO_5M)
case("M02-W-C5", "chat", "P1", "MUST_WRITE_BLOCK",
     "Chat 800 token 冷写：写入量应 768（三块）", [TWO[0]], prefix_tokens=800, patch=PCO_5M)
case("M02-W-01", "chat", "P0", "MUST_NO_REWRITE",
     "冷写 → 热读 → 复读：命中轮不该再写入（不重复计费）",
     [{"label": "write"}, {"label": "read"}, {"label": "reread"}],
     prefix_tokens=300, patch=PCO_5M)
case("M02-W-02", "chat", "P0", "MUST_WRITE_1H",
     "ttl=1h 冷写：1h 桶必须自己作证（不看等待时长）", [TWO[0]],
     prefix_tokens=300, patch=PCO_1H)
case("M02-W-03", "chat", "P1", "MUST_WRITE_5M",
     "ttl=5m 冷写：只能写进 5m 桶", [TWO[0]], prefix_tokens=300, patch=PCO_5M)
BULK = "追加材料：" + "数据" * 400
case("M02-W-04", "chat", "P1", "MUST_WRITE_DELTA",
     "多轮增量：第二轮只写新增部分，不该整段重写",
     [{"label": "r1", "note": "首轮写入"},
      {"label": "r2", "append_history": True, "append_user": BULK,
       "note": "续问一轮（带一段新材料，约 300+ token）"}],
     prefix_tokens=300, patch=PCO_5M)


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
