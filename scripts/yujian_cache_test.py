# -*- coding: utf-8 -*-
"""驭鉴缓存测试脚本 v1.7 —— 缓存参数 / 思考开关 / 温度限制对齐验收

断言来源（重要）：内嵌期望值 = 官方实测结果，不是「规范应然」。
    2026-12-01 用 Moonshot 官 Key（渠道 354，模型 kimi-k3.1-pro）对官方直连报告
    的 23 条探测做了实测复跑，期望值按实测回填：官方自己「照常 200」的探测，
    这里就期望 200，不再按「非法值应当 400」的应然口径判 DIFF。
    D 组温度口径经两轮探针纠正（166 / 354 一致，与模型名无关，跟思考开关走）：
      思考开（请求体不带 thinking）   → 只接受 1
      思考关（thinking.type=disabled）→ 只接受 0.6
      不带 temperature                → 两种模式都放行
    其余取值一律 400 `invalid temperature: only <X> is allowed for this model`。

四组用例
========
A. 缓存参数非法值（6 条）
    CHAT-CACHE-NEG-001/002    prompt_cache_options.mode / ttl 非法值 → 官方 400 + 点名
    RESP-CACHE-NEG-001/002    同上，Responses 协议 → 官方 400 + 点名
    MSG-CACHE-NEG-001/002     cache_control.type / ttl 非法值（Anthropic 表达）
                              官方实测：200 照常推理，非法值被静默吞掉（accept 语义）
    判定：4xx 用例必须 400 且错误文本命中被改坏的那个字段；accept 用例必须 200 ——
    官方接受即期望接受，官方拒绝即期望拒绝，两边反过来都算 DIFF。

B. 思考开关对齐（14 条）
    期望「开」的用例：必须有思考证据（思考 token > 0，或响应里出现思考内容块）。
    期望「关」的用例：必须能证 0（usage 明细里明确给出思考 token 且为 0）。
        官方实测里 CHAT-THINK-005 / MSG-THINK-002 / MSG-THINK-005 属于
        「200 且不给任何思考 token 明细」—— 这三条改为 off_or_absent：
        只要没有思考内容块、也没有 > 0 的思考 token 即通过，缺明细不再判证据不足
        （官方自己就是这个表现，拿它当不通过会天天报假阳）。
    中立用例（thinking.type=auto）：只要 200 且请求被正常处理，不判开关。
    阻塞用例（MSG-THINK-004）：官方未确认 effort 的完整字段路径，默认不发请求，
        标 BLOCKED；--allow-blocked 时才按 output_config.effort=none 试发。

C. Responses 工具选择拒绝（3 条，期望 400）
    tool_choice = "required" / "none" / {"type":"<bogus>"}
    判定：必须 400，且错误文本命中 tool_choice。

D. 温度限制（5 条，期望值按思考开关推导）
    允许值来自 TEMP_MODE_RULE：思考开 → 1，思考关 → 0.6（2026-12-01 实测，
    渠道 166 与 354 表现一致，与模型名无关）。
    TEMP-ON-OK    思考开 · 传 1.0        → 200
    TEMP-ON-BAD   思考开 · 传 0.6        → 400，错误点名 temperature 且只允许 1
    TEMP-OFF-OK   思考关 · 传 0.6        → 200
    TEMP-OFF-BAD  思考关 · 传 1.0        → 400，错误点名 temperature 且只允许 0.6
    TEMP-OMIT     不传 temperature       → 200（两种模式都放行）
    400 用例除状态码与字段名外，还校验错误文本里点名的允许值 —— 传错方向但
    被同一条消息拒绝（例如思考关传 1.0 却报「only 1」）也算 DIFF。

判定口径（与报告一致）
=====================
    PASS          期望状态码 + 期望语义都满足
    DIFF          行为与官方基线不一致（该 400 却 200、该 200 却 400、错误不指向字段）
    INSUFFICIENT  证据不足（多见于「思考关闭」但上游不给思考 token 明细）
    BLOCKED       用例参数路径未确认 / 模型温度规则未确认，未发请求
    ERROR         网络错误 / 5xx / 无法解析

    --status-only  判定只比状态码：期望 4xx 的用例只要同样被 4xx 拒绝就 PASS，
                   不再要求错误报文点名字段 / 含指定措辞（默认关闭，保持原口径）。
                   期望 200 的用例不受影响，200 侧的思考证据校验照旧生效。
                   用途：上游只给通用 400（如 400001「request parameters are
                   malformed」）时，拒绝行为与官方一致，不因报文粒度判 DIFF。

基线比对（仅 4xx 用例）
======================
    exact        错误原文与官方基线一致（归一化后逐字相同）
    same_field   措辞不同，但同样点名同一个字段
    different    既不一致也不点名同一字段

官方基线：自己跑一份（与官 Key 对齐）
=====================================
    脚本内嵌的基线是那份 2026-12-01 的报告。要让渠道去对齐「此刻的官方」，
    先用官方直连跑一份基线，再用 --baseline 比对手上的渠道：

        set YUJIAN_OFFICIAL_KEY=...                      # 官方 Moonshot Key
        python scripts/yujian_cache_test.py --official --save-baseline baselines/official.json
        python scripts/yujian_cache_test.py --url https://<gateway> --model <model> \
               --channel 354 --baseline baselines/official.json

    基线文件只存判定要素（状态码 / 错误是否指向字段 / 思考证据三态 / 错误原文），
    不存请求体与完整回包，可以入库传递。比对口径：

        4xx 用例   状态码相同 + 错误指向相同（full/partial/none）→ 一致
        200 用例   状态码相同 + 思考证据三态相同（on / zero / none）→ 一致
        BLOCKED    双方都未发请求，标 skipped 不参与比对
    一致保留原判定并在「对齐」列写 same；偏离则判 DIFF，说明里写清基线与实测各是什么。
    注意「缺明细（none）」与「真 0（zero）」不是一回事，不被当成对齐。

    参数覆盖组（--sweep）另有一套三态口径 —— 官方与渠道对同一取值的态度比大小：

        官方 200 · 渠道 400   → strict    更严格，静默处理：判定仍是 MAP，不计偏差、
                                          不进 --gate，只在汇总里单独列一行
        官方 400 · 渠道 200   → lenient   更宽松，判 DIFF：调用方会被静默放行，是真偏差
        两者状态码相同         → same      一致
        其它（例如一边 5xx）   → drift     标偏离，判 ERROR/DIFF

    这条「更严格静默处理」的要求来自实际验收口径：官方对非法值大多静默接受（200），
    渠道按规范拒绝（400）时调用方只是多收到一个明确报错，不构成不一致；反过来渠道
    宽松接受才是风险。

用法
====
    # 1) 离线自检（不联网，跑判定器与用例表完整性）
    python scripts/yujian_cache_test.py --self-test

    # 2) 实跑（Key 走环境变量，不要写在命令行里）
    set YUJIAN_API_KEY=...
    python scripts/yujian_cache_test.py --url https://<gateway> --model kimi-k3
    python scripts/yujian_cache_test.py --url ... --model ... --only cache
    python scripts/yujian_cache_test.py --url ... --model ... --only temp,think
    python scripts/yujian_cache_test.py --url ... --model ... --case CHAT-CACHE-NEG-001
    python scripts/yujian_cache_test.py --url ... --model ... --channel 408 --out reports/_yujian_408.json

    # 3) 官方基线 → 比对手上的渠道（与官 Key 对齐的推荐流程）
    set YUJIAN_OFFICIAL_KEY=...
    python scripts/yujian_cache_test.py --official --save-baseline baselines/official.json
    python scripts/yujian_cache_test.py --url ... --model ... --channel 354 ^
           --baseline baselines/official.json --out reports/_yujian_354_aligned.json

    # 4) 参数
    --official          官方直连预设（url/model 用官方默认，Key 只认官方键）
    --save-baseline P   把本次结果存成基线文件
    --baseline P        用外部基线比对，判定改为「与基线一致 / 偏离」
    --stream            用流式发（默认非流式，官方报告是非流式口径）
    --workers N         并发数（默认 4）
    --timeout N         单请求超时秒数（默认 60；思考组自动放宽到 120）
    --mask              输出与报告里的域名 / 渠道号打码
    --allow-blocked     允许跑本来标 BLOCKED 的用例

用例规模：23 条固定（cache 6 / think 14 / tool 3）+ D 组温度 3 条（按 --model 推导），
    默认一共 26 条；MSG-THINK-004 默认不发，实发 25 条。

退出码：0 = 正常跑完并落盘（DIFF/INSUFFICIENT 属结论，不算脚本故障）；
        1 = 传输层故障或有 5xx（本次测量不可信），加 --gate 时 DIFF/INSUFFICIENT 也非零；
        2 = 自检或参数错误。

注意：本脚本只做「参数对齐」，不测缓存命中与写入量。缓存块粒度、5m/1h 桶
存活、重复写入请用 scripts/pindu_cache_write_test.py（--only field）。
"""

import argparse
import hashlib
import io
import json
import os
import re
import sys
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor

VERSION = "1.7"
SCRIPT_TITLE = "驭鉴缓存测试脚本"

# 官方直连预设：--official 用这套默认值，Key 只认官方键（借网关 Key 会把基线测歪）
OFFICIAL_URL = "https://api.moonshot.cn"
OFFICIAL_MODEL = "kimi-k3.1-pro"
BASELINE_ENVS = ("YUJIAN_OFFICIAL_KEY", "MOONSHOT_API_KEY")

PROTOS = ("chat", "responses", "messages")
PROTO_CN = {"chat": "OpenAI Chat (/v1/chat/completions)",
            "responses": "OpenAI Responses (/v1/responses)",
            "messages": "Anthropic Messages (/v1/messages)"}
GROUPS = ("cache", "think", "tool", "temp")
GROUP_CN = {"cache": "A 缓存参数非法值", "think": "B 思考开关对齐",
            "tool": "C 工具选择拒绝", "temp": "D 温度限制（按思考开关）"}

SYSTEM_TEXT = "你是一个严谨的协议验收助手，回答保持一句话。"
USER_TEXT = "请用一句话说明你正在做什么。"

# 思考组要给思考留出 token 空间，其余组压到最小以减少耗时与费用。
MAX_OUT = {"cache": 32, "think": 512, "tool": 64}

THINK_ON, THINK_OFF, THINK_ANY = "on", "off", "any"
# 官方实测口径：200 且不给任何思考明细也算「思考没起来」，不判证据不足
THINK_OFF_OR_ABSENT = "off_or_absent"

# 温度限制跟「思考开关」走，不是跟模型名走（2026-12-01 两轮实测，166 与 354 一致）：
#   思考开（请求体不带 thinking）   → 只接受 1
#   思考关（thinking.type=disabled）→ 只接受 0.6
#   不带 temperature                → 两种模式都放行
TEMP_MODE_RULE = {"on": 1.0, "off": 0.6}
TEMP_MSG = "invalid temperature: only %s is allowed for this model"
# 各家措辞不同（官方「invalid temperature: …」/ 腾讯云「The request parameter
# temperature is invalid: …」），只校验语义核心，避免把措辞差异当行为差异。
TEMP_CORE = "only %s is allowed"

TOKEN_RE = re.compile(r"(reasoning|thinking|thought)[a-z_]*tokens?$", re.I)
BLOCK_TYPES = {"thinking", "reasoning", "reasoning_text", "thought", "thinking_delta"}
BLOCK_KEYS = ("reasoning_content", "reasoning", "thinking", "reasoning_text")
ERROR_KEYS = ("message", "error.message", "error", "detail", "error.message_text",
              "error.code", "error.type", "param", "error.param", "code")


# ---------------------------------------------------------------- 用例表
# set:  [(路径, 值)] —— 路径用点分，数字段表示列表下标；值为 MISSING 表示删除该键
# expect: {"status": int, "field": 字段路径或 None, "thinking": on|off|any|None}
MISSING = object()


def C(cid, group, proto, title, sets, expect, baseline="", note=""):
    return dict(id=cid, group=group, proto=proto, title=title, sets=sets,
                expect=expect, baseline=baseline, note=note)


CASES = [
    # ---------------- A. 缓存参数非法值 ----------------
    C("CHAT-CACHE-NEG-001", "cache", "chat", "非法缓存 mode（ephemeral）",
      [("prompt_cache_options", {"mode": "ephemeral", "ttl": "5m"})],
      {"status": 400, "field": "prompt_cache_options.mode", "thinking": None},
      "Invalid request: prompt_cache_options.mode: must be implicit or explicit"),
    C("CHAT-CACHE-NEG-002", "cache", "chat", "非法缓存 TTL（30M）",
      [("prompt_cache_options", {"mode": "implicit", "ttl": "30M"})],
      {"status": 400, "field": "prompt_cache_options.ttl", "thinking": None},
      "Invalid request: prompt_cache_options.ttl: must be 5m or 1h"),
    C("RESP-CACHE-NEG-001", "cache", "responses", "非法缓存 mode（ephemeral）",
      [("prompt_cache_options", {"mode": "ephemeral", "ttl": "5m"})],
      {"status": 400, "field": "prompt_cache_options.mode", "thinking": None},
      "invalid_request_error: invalid_request_error: prompt_cache_options.mode: "
      "must be implicit or explicit"),
    C("RESP-CACHE-NEG-002", "cache", "responses", "非法缓存 TTL（30M）",
      [("prompt_cache_options", {"mode": "implicit", "ttl": "30M"})],
      {"status": 400, "field": "prompt_cache_options.ttl", "thinking": None},
      "invalid_request_error: invalid_request_error: prompt_cache_options.ttl: "
      "must be 5m or 1h"),
    C("MSG-CACHE-NEG-001", "cache", "messages", "非法缓存 type（readonly）",
      [("system.0.cache_control", {"type": "readonly", "ttl": "5m"})],
      {"status": 200, "field": None, "thinking": None, "accept": True},
      note="官方实测（渠道 354 · kimi-k3.1-pro，2026-12-01）：200 照常推理，"
           "非法 type 被静默吞掉 —— 期望值按官方行为取 200，不再按应然 400 判"),
    C("MSG-CACHE-NEG-002", "cache", "messages", "非法缓存 TTL（30M）",
      [("system.0.cache_control", {"type": "ephemeral", "ttl": "30M"})],
      {"status": 200, "field": None, "thinking": None, "accept": True},
      note="官方实测（渠道 354 · kimi-k3.1-pro，2026-12-01）：200 照常推理，"
           "非法 ttl 被静默吞掉 —— 期望值按官方行为取 200"),

    # ---------------- B. 思考开关对齐 ----------------
    C("MSG-THINK-001", "think", "messages", "reasoning.effort=none",
      [("reasoning", {"effort": "none"})],
      {"status": 200, "field": None, "thinking": THINK_ON}),
    C("MSG-THINK-002", "think", "messages", "output_config.effort=none",
      [("output_config", {"effort": "none"})],
      {"status": 200, "field": None, "thinking": THINK_OFF_OR_ABSENT},
      note="官方实测：200 且没有思考内容、也没有思考 token 明细 —— 官方同表现，"
           "按 off_or_absent 判通过"),
    C("MSG-THINK-003", "think", "messages", "thinking.type=auto",
      [("thinking", {"type": "auto"})],
      {"status": 200, "field": None, "thinking": THINK_ANY}),
    C("MSG-THINK-004", "think", "messages", "thinking enabled + effort none",
      [("thinking", {"type": "enabled"}), ("output_config", {"effort": "none"})],
      {"status": 200, "field": None, "thinking": THINK_ON},
      note="官方报告标阻塞：effort 的完整字段路径未确认，默认不发请求"),
    C("MSG-THINK-005", "think", "messages", "thinking.type=disabled",
      [("thinking", {"type": "disabled"})],
      {"status": 200, "field": None, "thinking": THINK_OFF_OR_ABSENT},
      note="官方实测：200，无思考内容也无 token 明细"),
    C("CHAT-THINK-001", "think", "chat", "reasoning_effort=off",
      [("reasoning_effort", "off")],
      {"status": 200, "field": None, "thinking": THINK_ON}),
    C("CHAT-THINK-002", "think", "chat", "thinking.type=auto",
      [("thinking", {"type": "auto"})],
      {"status": 400, "field": "thinking", "thinking": None},
      "Invalid request: invalid value for thinking type: auto"),
    C("CHAT-THINK-003", "think", "chat", "thinking.effort=none",
      [("thinking", {"effort": "none"})],
      {"status": 400, "field": "thinking", "thinking": None},
      "Invalid request: invalid value for thinking effort level: none"),
    C("CHAT-THINK-004", "think", "chat", "enable_thinking=false",
      [("enable_thinking", False)],
      {"status": 200, "field": None, "thinking": THINK_ON},
      note="官方实测反直觉：enable_thinking=false 时思考仍是开启的"),
    C("CHAT-THINK-005", "think", "chat", "thinking.type=disabled",
      [("thinking", {"type": "disabled"})],
      {"status": 200, "field": None, "thinking": THINK_OFF_OR_ABSENT},
      note="官方实测：200，无思考内容也无 token 明细"),
    C("RESP-THINK-001", "think", "responses", "reasoning.effort=none",
      [("reasoning", {"effort": "none"})],
      {"status": 400, "field": "reasoning.effort", "thinking": None},
      'invalid_request_error: invalid_request_error: reasoning.effort value "none" '
      "is not supported"),
    C("RESP-THINK-002", "think", "responses", "reasoning.summary=none",
      [("reasoning", {"summary": "none"})],
      {"status": 400, "field": "reasoning.summary", "thinking": None},
      'invalid_request_error: invalid_request_error: reasoning.summary "none" is not '
      "a Responses wire value; Codex omits summary instead"),
    C("RESP-THINK-003", "think", "responses", "enable_thinking=false",
      [("enable_thinking", False)],
      {"status": 200, "field": None, "thinking": THINK_ON},
      note="官方实测：思考仍开启（与 chat 同款反直觉）"),
    C("RESP-THINK-004", "think", "responses", "thinking.type=disabled",
      [("thinking", {"type": "disabled"})],
      {"status": 200, "field": None, "thinking": THINK_ON},
      note="官方实测：该协议下 disabled 不生效，思考仍开启"),

    # ---------------- C. 工具选择拒绝 ----------------
    C("RESP-TOOL-001", "tool", "responses", 'tool_choice="required"',
      [("tool_choice", "required")],
      {"status": 400, "field": "tool_choice", "thinking": None},
      'invalid_request_error: responses: unsupported tool_choice value: "required"'),
    C("RESP-TOOL-002", "tool", "responses", 'tool_choice="none"',
      [("tool_choice", "none")],
      {"status": 400, "field": "tool_choice", "thinking": None},
      'invalid_request_error: responses: unsupported tool_choice value: "none"'),
    C("RESP-TOOL-003", "tool", "responses", 'tool_choice={"type":"zqx_bogus_choice"}',
      [("tool_choice", {"type": "zqx_bogus_choice"})],
      {"status": 400, "field": "tool_choice", "thinking": None},
      'invalid_request_error: responses: unsupported tool_choice type: '
      '"zqx_bogus_choice"'),
]

# 官方基线里明确标「阻塞」的用例：默认不发请求
BLOCKED_CASES = {"MSG-THINK-004": "官方未确认 effort 的完整字段路径，未发送请求"}


def _num(x):
    return ("%g" % x)


def temp_cases(model):
    """D 组：温度限制。规则按思考开关取值（2026-12-01 实测），与模型名无关。

    model 参数保留是为了调用方签名稳定与报告里写模型名，不参与规则推导。
    """
    on_v = TEMP_MODE_RULE["on"]
    off_v = TEMP_MODE_RULE["off"]
    off_set = ("thinking", {"type": "disabled"})
    return [
        C("TEMP-ON-OK", "temp", "chat", "思考开 · 传 %s" % _num(on_v),
          [("temperature", on_v)],
          {"status": 200, "field": None, "thinking": None},
          note="思考开时只接受 %s；不传 temperature 时无此限制" % _num(on_v)),
        C("TEMP-ON-BAD", "temp", "chat", "思考开 · 传 %s" % _num(off_v),
          [("temperature", off_v)],
          {"status": 400, "field": "temperature", "thinking": None,
           "msg_contains": [TEMP_CORE % _num(on_v)]},
          TEMP_MSG % _num(on_v)),
        C("TEMP-OFF-OK", "temp", "chat", "思考关 · 传 %s（thinking.type=disabled）" % _num(off_v),
          [off_set, ("temperature", off_v)],
          {"status": 200, "field": None, "thinking": None},
          note="思考关时只接受 %s" % _num(off_v)),
        C("TEMP-OFF-BAD", "temp", "chat", "思考关 · 传 %s（thinking.type=disabled）" % _num(on_v),
          [off_set, ("temperature", on_v)],
          {"status": 400, "field": "temperature", "thinking": None,
           "msg_contains": [TEMP_CORE % _num(off_v)]},
          TEMP_MSG % _num(off_v)),
        C("TEMP-OMIT", "temp", "chat", "不传 temperature（思考默认）",
          [("temperature", MISSING)],
          {"status": 200, "field": None, "thinking": None},
          note="两种模式下不带 temperature 都放行"),
    ]


def all_cases(model):
    return list(CASES) + temp_cases(model)


# ------------------------------------------------- 参数覆盖验收（opt-in，--cover）
# NewAPI 渠道设置里有「参数覆盖」(param_override)：中转层在转发前用 operations DSL
# 改写请求体（源：relay/common/override.go，mode 含 set / delete / replace / regex_replace
# / prune_objects / return_error 等，path 支持 * 通配）。这里给一份「把非法参数静默掉」
# 的推荐配置，并验收集只挑「不带覆盖会 4xx 拒绝」的用例——期望值改成 200。
OVERRIDE_COVERS = {
    "cache_control": ["CHAT-CACHE-NEG-001", "CHAT-CACHE-NEG-002",
                      "RESP-CACHE-NEG-001", "RESP-CACHE-NEG-002"],
    "system.*.cache_control": ["MSG-CACHE-NEG-001", "MSG-CACHE-NEG-002"],
    "messages.*.cache_control": ["MSG-CACHE-NEG-001", "MSG-CACHE-NEG-002"],
    "messages.*.content.*.cache_control": ["MSG-CACHE-NEG-001", "MSG-CACHE-NEG-002"],
    "prompt_cache_options": ["CHAT-CACHE-NEG-001", "CHAT-CACHE-NEG-002",
                             "RESP-CACHE-NEG-001", "RESP-CACHE-NEG-002"],
    "reasoning_effort": ["CHAT-THINK-001", "CHAT-THINK-003", "SWEEP-EFF-01", "SWEEP-EFF-07",
                         "SWEEP-EFF-08"],
    "thinking": ["CHAT-THINK-002", "CHAT-THINK-003", "CHAT-THINK-005", "MSG-THINK-002",
                 "MSG-THINK-005", "TEMP-ON-BAD", "TEMP-OFF-BAD"],
    "tool_choice": ["RESP-TOOL-001", "RESP-TOOL-002", "RESP-TOOL-003"],
    "temperature": ["TEMP-ON-BAD", "TEMP-OFF-BAD"],
}
COVER_GROUPS = ("cache", "temp", "tool")


def override_rules():
    """推荐参数覆盖规则（delete 语义 = 客户端没传，最贴近「把非法参数静默掉」）。"""
    return [{"path": p, "mode": "delete"} for p in OVERRIDE_COVERS]


def override_payload():
    return {"operations": override_rules()}


def emit_override(path=None):
    body = override_payload()
    text = json.dumps(body, ensure_ascii=False, indent=2)
    if path:
        d = os.path.dirname(path)
        if d and not os.path.isdir(d):
            os.makedirs(d, exist_ok=True)
        with io.open(path, "w", encoding="utf-8") as f:
            f.write(text + "\n")
    print("推荐参数覆盖（粘到 NewAPI 渠道设置 → 参数覆盖）：\n")
    print(text)
    print("\n每条规则救回的用例：")
    for rule in override_rules():
        ids = OVERRIDE_COVERS.get(rule["path"]) or []
        print("  %-34s %s" % (rule["path"], ", ".join(ids) if ids else "-"))
    if path:
        print("\n已写入 %s" % path)
    return body


def cover_cases(model=None):
    """参数覆盖验收集：只挑「不带覆盖会 4xx 拒绝」的用例，期望值改成 200。

    官方本就 200 的用例（accept 语义 / off_or_absent）在这里没有信息量：覆盖与否都是
    200，证明不了覆盖生效，所以排除。
    """
    out = []
    for c in all_cases(model):
        if c["group"] not in COVER_GROUPS:
            continue
        if (c.get("expect") or {}).get("status") == 200:
            continue
        d = dict(c)
        d["group"] = "cover"
        d["cover_of"] = c["id"]
        d["expect"] = {"status": 200, "field": None, "thinking": None}
        out.append(d)
    return out


# ------------------------------------------------- 参数覆盖扫描（opt-in，--sweep）
# 只记录「接受 / 拒绝」的事实，不下 PASS/DIFF 结论：官方对同一取值是否接受，
# 靠两个渠道各跑一遍同一张表横向对比得出，避免拿「应然」当基线。
SWEEP_TYPE = ["ephemeral", "readonly", "persistent", "EPHEMERAL", "", None]
SWEEP_TTL = ["5m", "1h", "30m", "30M", "1H", 3600, ""]
SWEEP_EFFORT = ["off", "none", "minimal", "low", "medium", "high", "xhigh", "max", ""]


def _sweep_expect():
    return {"status": None, "field": None, "thinking": None}


def sweep_cases():
    """三组取值扫描，共 25 条：cache_control.type 8 / cache_control.ttl 8 / reasoning_effort 9。"""
    out = []
    for i, v in enumerate(SWEEP_TYPE, 1):
        out.append(C("SWEEP-TYPE-%02d" % i, "sweep", "messages",
                     "cache_control.type=%r" % (v,),
                     [("system.0.cache_control", {"type": v, "ttl": "5m"})],
                     _sweep_expect(),
                     note="缺 ttl 时是否仍接受，看 SWEEP-TTL-08"))
    out.append(C("SWEEP-TYPE-07", "sweep", "messages", "只给 ttl 不给 type",
                 [("system.0.cache_control", {"ttl": "5m"})], _sweep_expect(),
                 note="省略 type，看是「缺字段报错」还是「静默默认」"))
    out.append(C("SWEEP-TYPE-08", "sweep", "messages", "cache_control 空对象",
                 [("system.0.cache_control", {})], _sweep_expect(),
                 note="空对象：合法默认 / 缺必需字段 / 直接忽略"))
    for i, v in enumerate(SWEEP_TTL, 1):
        out.append(C("SWEEP-TTL-%02d" % i, "sweep", "messages",
                     "cache_control.ttl=%r" % (v,),
                     [("system.0.cache_control", {"type": "ephemeral", "ttl": v})],
                     _sweep_expect(),
                     note="官方文档 ttl 只列 5m / 1h"))
    out.append(C("SWEEP-TTL-08", "sweep", "messages", "只给 type 不给 ttl",
                 [("system.0.cache_control", {"type": "ephemeral"})], _sweep_expect(),
                 note="省略 ttl：走默认档还是报缺字段"))
    for i, v in enumerate(SWEEP_EFFORT, 1):
        out.append(C("SWEEP-EFF-%02d" % i, "sweep", "chat",
                     "reasoning_effort=%r" % (v,),
                     [("reasoning_effort", v)], _sweep_expect(),
                     note="官方对 off 返回 200（被忽略）；其余取值待对比确认"))
    return out


def sweep_pool():
    """给比对脚本用的取值标签：{用例 id: (组, 取值)}。"""
    pool = {}
    for c in sweep_cases():
        v = None
        for path, val in c["sets"]:
            if path.endswith(".type") or path == "reasoning_effort":
                v = val if not isinstance(val, dict) else None
        pool[c["id"]] = (c["group"], c["title"])
    return pool


# ---------------------------------------------------------------- 基础请求体
def base_payload(proto, model, group, stream):
    max_out = MAX_OUT.get(group, 64)
    if proto == "messages":
        return {
            "model": model,
            "system": [{"type": "text", "text": SYSTEM_TEXT}],
            "messages": [{"role": "user", "content": USER_TEXT}],
            "max_tokens": max_out,
            "stream": bool(stream),
        }
    if proto == "responses":
        return {
            "model": model,
            "input": [{"role": "system", "content": SYSTEM_TEXT},
                      {"role": "user", "content": USER_TEXT}],
            "max_output_tokens": max_out,
            "stream": bool(stream),
        }
    return {
        "model": model,
        "messages": [{"role": "system", "content": SYSTEM_TEXT},
                     {"role": "user", "content": USER_TEXT}],
        "max_completion_tokens": max_out,
        "stream": bool(stream),
    }


def set_path(obj, path, value):
    """点分路径赋值，数字段当下标。中间节点不存在就建（按下一段是不是数字决定容器类型）。"""
    parts = path.split(".")
    cur = obj
    for i, key in enumerate(parts[:-1]):
        nxt = parts[i + 1]
        if key.isdigit():
            idx = int(key)
            while len(cur) <= idx:
                cur.append({})
            if cur[idx] is None:
                cur[idx] = [] if nxt.isdigit() else {}
            cur = cur[idx]
        else:
            if not isinstance(cur.get(key), (dict, list)):
                cur[key] = [] if nxt.isdigit() else {}
            cur = cur[key]
    last = parts[-1]
    if last.isdigit():
        idx = int(last)
        while len(cur) <= idx:
            cur.append(None)
        cur[idx] = None if value is MISSING else value
    elif value is MISSING:
        cur.pop(last, None)
    else:
        cur[last] = value


def build_payload(case, model, stream):
    payload = base_payload(case["proto"], model, case["group"], stream)
    for path, value in case["sets"]:
        set_path(payload, path, value)
    return payload


def endpoint(base, proto):
    base = (base or "").rstrip("/")
    tail = {"messages": "/v1/messages", "responses": "/v1/responses",
            "chat": "/v1/chat/completions"}[proto]
    if base.endswith("/v1"):
        base = base[:-3]
    return base + tail


def headers_for(proto, key):
    if proto == "messages":
        return {"Content-Type": "application/json", "x-api-key": key,
                "anthropic-version": "2023-06-01"}
    return {"Content-Type": "application/json", "Authorization": "Bearer " + key}


# ---------------------------------------------------------------- 发送
def send(url, headers, payload, timeout, retries=2):
    body = json.dumps(payload).encode("utf-8")
    out = {"status_code": None, "headers": {}, "raw": "", "parsed": None,
           "error": None, "elapsed_ms": None}
    for attempt in range(retries + 1):
        req = urllib.request.Request(url, headers=headers, data=body)
        t0 = time.time()
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                out["status_code"] = resp.status
                out["headers"] = dict(resp.headers.items())
                chunks = [ln.decode("utf-8", errors="replace") for ln in resp]
                out["raw"] = "".join(chunks)
                out["elapsed_ms"] = round((time.time() - t0) * 1000, 2)
                try:
                    out["parsed"] = json.loads(out["raw"])
                except Exception:
                    pass
            return out
        except urllib.error.HTTPError as e:
            out["status_code"] = e.code
            try:
                out["headers"] = dict(e.headers.items())
            except Exception:
                pass
            try:
                out["raw"] = e.read().decode("utf-8", errors="replace")
            except Exception:
                out["raw"] = ""
            out["error"] = "HTTPError %s" % e.code
            out["elapsed_ms"] = round((time.time() - t0) * 1000, 2)
            try:
                out["parsed"] = json.loads(out["raw"])
            except Exception:
                pass
            if e.code in (429, 500, 502, 503, 504) and attempt < retries:
                time.sleep(min(2.0 * (attempt + 1), 8))
                continue
            return out
        except Exception as e:
            out["error"] = "%s: %s" % (type(e).__name__, e)
            out["elapsed_ms"] = round((time.time() - t0) * 1000, 2)
            if attempt < retries:
                time.sleep(min(2.0 * (attempt + 1), 8))
                continue
            return out
    return out


# ---------------------------------------------------------------- 解析与判定
def iter_json_objects(res):
    """非流式给 parsed；流式把每条 data: 拆出来。返回 dict 列表。"""
    objs = []
    if isinstance(res.get("parsed"), (dict, list)):
        objs.append(res["parsed"])
    for line in (res.get("raw") or "").split("\n"):
        s = line.strip()
        if s.startswith("data:"):
            d = s[5:].strip()
            if d and d != "[DONE]":
                try:
                    objs.append(json.loads(d))
                except Exception:
                    continue
    return objs


def deep_walk(obj, path="", acc=None):
    if acc is None:
        acc = []
    if isinstance(obj, dict):
        for k, v in obj.items():
            p = "%s.%s" % (path, k) if path else k
            acc.append((p, v))
            deep_walk(v, p, acc)
    elif isinstance(obj, list):
        for i, v in enumerate(obj):
            deep_walk(v, "%s[%d]" % (path, i), acc)
    return acc


def error_text(res):
    objs = iter_json_objects(res)
    parts = []
    for obj in objs:
        for path, val in deep_walk(obj):
            leaf = path.split(".")[-1]
            if leaf in ("message", "msg", "detail", "param", "code", "type") \
                    and isinstance(val, (str, int, float)) and not isinstance(val, bool):
                parts.append("%s=%s" % (path, val))
    if not parts and res.get("raw"):
        parts.append(res["raw"][:400])
    return " | ".join(parts)


def thinking_evidence(res):
    """-> dict(tokens={字段:值}, blocks=[块类型], has_any=bool)"""
    tokens = {}
    blocks = []
    for obj in iter_json_objects(res):
        for path, val in deep_walk(obj):
            leaf = path.split(".")[-1]
            if isinstance(val, (int, float)) and not isinstance(val, bool) \
                    and TOKEN_RE.search(leaf):
                tokens[path] = val
            elif leaf == "type" and isinstance(val, str) and val.lower() in BLOCK_TYPES:
                blocks.append(val.lower())
            elif leaf in BLOCK_KEYS and val:
                blocks.append(leaf)
    return {"tokens": tokens, "blocks": sorted(set(blocks)),
            "has_any": bool(tokens) or bool(blocks),
            "positive": any(v > 0 for v in tokens.values()) or bool(blocks)}


def norm_text(s):
    s = re.sub(r"invalid_request_error:\s*", "", (s or "").lower())
    s = re.sub(r"[^a-z0-9_.\s]", " ", s)
    return re.sub(r"\s+", " ", s).strip()


def field_hit(err, field):
    if not field:
        return "n/a"
    err_l = (err or "").lower()
    if field.lower() in err_l:
        return "full"
    tail = field.split(".")[-1].lower()
    if len(tail) >= 4 and re.search(r"\b%s\b" % re.escape(tail), err_l):
        return "partial"
    return "none"


def baseline_align(err, baseline):
    if not baseline:
        return "n/a"
    a, b = norm_text(err), norm_text(baseline)
    if not a:
        return "different"
    if a == b or b in a:
        return "exact"
    fa = set(re.findall(r"[a-z_]+(?:\.[a-z_]+)+", a))
    fb = set(re.findall(r"[a-z_]+(?:\.[a-z_]+)+", b))
    if fa & fb:
        return "same_field"
    wa, wb = set(a.split()), set(b.split())
    if wa and wb and len(wa & wb) / float(len(wa | wb)) >= 0.6:
        return "same_field"
    return "different"


def judge(case, res, extras=None, status_only=False):
    """返回 verdict 与理由。纯函数，自检直接喂假响应。

    status_only=True 时（--status-only），期望 4xx 的用例只比状态码：
    拒绝行为一致即 PASS，不再要求错误报文点名字段或包含指定措辞。
    期望 200 的用例不受影响——200 侧的思考证据校验仍然生效。
    """
    exp = case["expect"]
    status = res.get("status_code")
    err = error_text(res)
    out = {"verdict": None, "reason": "", "error_text": err,
           "field_hit": "n/a", "baseline_align": "n/a", "thinking": None}
    if extras:
        out.update(extras)
    if res.get("error") and status is None:
        out["verdict"] = "ERROR"
        out["reason"] = "请求未完成：%s" % res["error"]
        return out
    if status is None:
        out["verdict"] = "ERROR"
        out["reason"] = "无状态码"
        return out
    if status >= 500:
        out["verdict"] = "ERROR"
        out["reason"] = "上游 %s" % status
        return out

    # --- 参数覆盖验收：非法参数被渠道 param_override 静默掉 → 期望 200 ---
    if case.get("group") == "cover":
        if status == 200:
            out["verdict"] = "SILENCED"
            out["reason"] = "200 静默放过（覆盖生效）"
        elif 400 <= status < 500:
            out["verdict"] = "STILL_400"
            out["reason"] = "仍被拒（%s）：%s" % (status, (err or "")[:140] or "无错误文本")
        else:
            out["verdict"] = "ERROR"
            out["reason"] = "状态码 %s 非预期" % status
        return out

    # --- 参数覆盖扫描：只记录事实（接受 / 拒绝），对错交给跨渠道比对 ---
    if case.get("group") == "sweep":
        if status == 200:
            out["verdict"] = "MAP"
            out["reason"] = "接受（200）"
        elif 400 <= status < 500:
            out["verdict"] = "MAP"
            out["field_hit"] = field_hit(err, "type") if "cache_control" in (
                case.get("title") or "") else field_hit(err, "reasoning_effort")
            out["reason"] = "拒绝（%s）：%s" % (status, (err or "")[:140] or "无错误文本")
        else:
            out["verdict"] = "ERROR"
            out["reason"] = "状态码 %s 非预期" % status
        return out

    # --- 期望 4xx ---
    if exp["status"] >= 400:
        out["field_hit"] = field_hit(err, exp.get("field"))
        out["baseline_align"] = baseline_align(err, case.get("baseline"))
        if status_only:
            if 400 <= status < 500:
                out["verdict"] = "PASS"
                if status == exp["status"]:
                    out["reason"] = ("%s 拒绝，状态码一致（--status-only 不校验报错文案）"
                                     % status)
                else:
                    out["reason"] = ("%s 拒绝，与期望 %s 同属 4xx（--status-only 不校验报错文案）"
                                     % (status, exp["status"]))
            elif status == 200:
                out["verdict"] = "DIFF"
                out["reason"] = "期望 %s 拒绝，实际 200（静默忽略或照常推理）" % exp["status"]
            else:
                out["verdict"] = "ERROR"
                out["reason"] = "状态码 %s 非预期" % status
            return out
        miss = [s for s in (exp.get("msg_contains") or [])
                if s.lower() not in (err or "").lower()]
        if 400 <= status < 500:
            if out["field_hit"] == "none":
                out["verdict"] = "DIFF"
                out["reason"] = "%s 拒绝，但错误未指向 %s" % (status, exp["field"])
            elif miss:
                out["verdict"] = "DIFF"
                out["reason"] = ("%s 拒绝，但错误文本未包含 %s（实际：%s）"
                                 % (status, " / ".join(miss), (err or "")[:160]))
            elif out["field_hit"] == "full":
                out["verdict"] = "PASS"
                out["reason"] = "%s 拒绝，错误点名 %s" % (status, exp["field"])
            else:
                out["verdict"] = "PASS"
                out["reason"] = ("%s 拒绝，错误只命中字段末段（未给出完整路径 %s）"
                                 % (status, exp["field"]))
        elif status == 200:
            out["verdict"] = "DIFF"
            out["reason"] = "期望 %s 拒绝，实际 200（静默忽略或照常推理）" % exp["status"]
        else:
            out["verdict"] = "ERROR"
            out["reason"] = "状态码 %s 非预期" % status
        return out

    # --- 期望 200 ---
    if status != 200:
        if exp.get("accept"):
            out["verdict"] = "DIFF"
            out["reason"] = ("与官方不一致：官方实测 200 照常接受，实际 %s（%s）"
                             % (status, err[:120] or "无错误文本"))
        else:
            out["verdict"] = "DIFF"
            out["reason"] = "期望 200，实际 %s（%s）" % (status, err[:120] or "无错误文本")
        return out
    if exp.get("accept"):
        out["verdict"] = "PASS"
        out["reason"] = "200，与官方一致：非法值被静默接受，请求照常处理"
        return out
    want = exp.get("thinking")
    if want in (None, THINK_ANY):
        out["verdict"] = "PASS"
        out["reason"] = "200，开关中立（只要求请求被正常处理）"
        return out
    ev = thinking_evidence(res)
    out["thinking"] = {"tokens": ev["tokens"], "blocks": ev["blocks"]}
    if want == THINK_ON:
        if ev["positive"]:
            out["verdict"] = "PASS"
            out["reason"] = "200，存在思考证据（%s）" % _ev_str(ev)
        else:
            out["verdict"] = "DIFF"
            out["reason"] = "200，但没有任何思考证据（期望开启）"
        return out
    # want == off_or_absent：官方口径 —— 没内容块、没有 >0 的思考 token 即通过
    if want == THINK_OFF_OR_ABSENT:
        if ev["blocks"] or any(v > 0 for v in ev["tokens"].values()):
            out["verdict"] = "DIFF"
            out["reason"] = "期望关闭（官方口径：无明细也算关闭），实测仍有思考（%s）" % _ev_str(ev)
        elif ev["tokens"]:
            zeros = sorted({k.split(".")[-1] for k, v in ev["tokens"].items() if v == 0})
            out["verdict"] = "PASS"
            out["reason"] = "200，思考 token 明细为 0（%s）" % ", ".join(zeros)
        else:
            out["verdict"] = "PASS"
            out["reason"] = "200，无思考内容也无思考 token 明细（与官方同表现）"
        return out
    # want == off：必须能证 0
    zeros = {k: v for k, v in ev["tokens"].items() if v == 0}
    if ev["blocks"] or any(v > 0 for v in ev["tokens"].values()):
        out["verdict"] = "DIFF"
        out["reason"] = "期望关闭，实测仍有思考（%s）" % _ev_str(ev)
    elif zeros:
        out["verdict"] = "PASS"
        out["reason"] = "200，思考 token 明细为 0（%s）" % ", ".join(sorted(zeros))
    else:
        out["verdict"] = "INSUFFICIENT"
        out["reason"] = "200，未见思考内容但缺少思考 token 明细，不能视为 0"
    return out


def _ev_str(ev):
    bits = []
    if ev["tokens"]:
        bits.append("token " + ", ".join("%s=%s" % (k.split(".")[-1], v)
                                         for k, v in sorted(ev["tokens"].items())))
    if ev["blocks"]:
        bits.append("内容块 " + "/".join(ev["blocks"]))
    return "；".join(bits) or "无"


def compare_sweep(paths):
    """把多份扫描结果并排比对：同一取值在 A 被接受、在 B 被拒绝，一眼能看出来。

    只读 JSON，不发请求；缺某条（某渠道没跑该组）记「—」。
    """
    sets = []
    for p in paths:
        with io.open(p, encoding="utf-8") as f:
            doc = json.load(f)
        m = doc.get("meta") or {}
        c = doc.get("config") or {}
        label = (c.get("channel") or c.get("model")
                 or (c.get("url") or "").replace("https://", ""))
        rows = {r["id"]: r for r in (doc.get("results") or doc.get("rows") or [])
                if r.get("group") == "sweep"}
        sets.append((p, label or os.path.basename(p), rows))
    ids = []
    for _, _, rows in sets:
        for i in rows:
            if i not in ids:
                ids.append(i)
    ids.sort()

    # 两个文件同渠道（比如同一渠道跑了两轮）时，列头补文件名区分
    labels = [lab for _, lab, _ in sets]
    if len(set(labels)) != len(labels):
        fixed = []
        for p, lab, _ in sets:
            fixed.append("%s@%s" % (lab, os.path.basename(p).replace(".json", "")))
        sets = [(s[0], fixed[k], s[2]) for k, s in enumerate(sets)]

    def cell(r):
        if not r:
            return "—"
        if r.get("verdict") == "MAP":
            return "接受" if (r.get("status_code") == 200) else "拒绝"
        return str(r.get("status_code"))

    titles = {}
    for _, _, rows in sets:
        for i, r in rows.items():
            titles[i] = r.get("title") or i
    tw = max(12, max([len(lab) for _, lab, _ in sets] + [0]) + 2)
    head = "取值".ljust(26) + "".join(("%s" % lab).ljust(tw) for _, lab, _ in sets)
    print("\n参数覆盖比对（接受 / 拒绝 / — 未跑）")
    print("-" * (26 + tw * len(sets)))
    print(head)
    for i in ids:
        line = titles.get(i, i)[:24].ljust(26)
        line += "".join(("%s" % cell(rows.get(i))).ljust(tw) for _, _, rows in sets)
        print(line)

    diff = 0
    for i in ids:
        vals = {cell(rows.get(i)) for _, _, rows in sets}
        if len(vals) > 1 and "—" not in vals:
            diff += 1
    print("分歧取值 %d 条（各渠道判定不一致）" % diff)
    return diff


# ---------------------------------------------------------------- 执行
def run_case(case, cfg):
    # 阻塞用例先判，避免「发了请求再说阻塞」这种既费钱又自相矛盾的做法
    block_reason = BLOCKED_CASES.get(case["id"]) or case.get("blocked")
    if block_reason and not cfg["allow_blocked"]:
        return {"id": case["id"], "group": case["group"], "proto": case["proto"],
                "title": case["title"], "expect": case["expect"],
                "note": case.get("note", ""), "status_code": None, "elapsed_ms": 0,
                "request_keys": [], "request_patch": [],
                "raw_head": "", "verdict": "BLOCKED", "reason": block_reason,
                "field_hit": "n/a", "baseline_align": "n/a", "thinking": None}
    payload = build_payload(case, cfg["model"], cfg["stream"])
    url = endpoint(cfg["url"], case["proto"])
    timeout = 120 if case["group"] == "think" else cfg["timeout"]
    t0 = time.time()
    res = send(url, headers_for(case["proto"], cfg["key"]), payload, timeout)
    rec = {
        "id": case["id"], "group": case["group"], "proto": case["proto"],
        "title": case["title"], "expect": case["expect"],
        "note": case.get("note", ""),
        "status_code": res.get("status_code"),
        "elapsed_ms": res.get("elapsed_ms") or round((time.time() - t0) * 1000, 2),
        "request_keys": sorted(payload.keys()),
        "request_patch": [{"path": p, "value": (None if v is MISSING else v)}
                          for p, v in case["sets"]],
        "raw_head": (res.get("raw") or "")[:4000],
    }
    rec.update(judge(case, res, status_only=cfg.get("status_only", False)))
    if block_reason:
        rec["reason"] = "[人工放行] " + rec.get("reason", "")
    return rec


def pick_cases(groups, only_ids, allow_blocked, model=None, with_sweep=False,
               with_cover=False):
    """筛选用例。BLOCKED 用例保留在表里（执行时标 BLOCKED），让报告能体现这条用例存在。"""
    pool = all_cases(model)
    if with_sweep:
        pool = pool + sweep_cases()
    if with_cover:
        pool = pool + cover_cases(model)
    sel = [c for c in pool if (not groups or c["group"] in groups)]
    if only_ids:
        wanted = {x.strip().upper() for x in only_ids}
        sel = [c for c in sel if c["id"].upper() in wanted]
    return sel


def mask_cfg(cfg):
    m = dict(cfg)
    m["url"] = re.sub(r"https?://([^/]+)", "https://<gateway>", cfg.get("url") or "")
    if cfg.get("channel"):
        m["channel"] = "<channel>"
    m.pop("key", None)
    m["key_fp"] = key_fp(cfg.get("key"))
    return m


def key_fp(key):
    if not key:
        return "none"
    return "sha256:" + hashlib.sha256(key.encode("utf-8")).hexdigest()[:8]


def resolve_key(cli_key, channel):
    key = cli_key or os.environ.get("YUJIAN_API_KEY") or os.environ.get("NEWAPI_ADMIN_KEY")
    if not key:
        for env in ("PINDU_CN_TOKEN", "NEWAPI_KEY", "OPENAI_API_KEY"):
            if os.environ.get(env):
                key = os.environ[env]
                break
    if not key:
        try:
            import winreg
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Environment") as reg:
                for env in ("YUJIAN_API_KEY", "NEWAPI_ADMIN_KEY", "PINDU_CN_TOKEN"):
                    try:
                        v, _ = winreg.QueryValueEx(reg, env)
                    except FileNotFoundError:
                        continue
                    if v:
                        key = v
                        break
        except Exception:
            pass
    if not key:
        raise SystemExit("未找到 Key：请设置环境变量 YUJIAN_API_KEY（不要写在命令行里）")
    if channel:
        parts = key.strip().split("-")
        if len(parts) >= 3 and parts[-1].isdigit():
            key = "-".join(parts[:-1])
        key = "%s-%s" % (key, channel)
    return key


def resolve_official_key(cli_key):
    """官方直连 Key：只认官方键（YUJIAN_OFFICIAL_KEY / MOONSHOT_API_KEY）。

    不借用 NEWAPI_ADMIN_KEY 那类网关 Key —— 拿网关 Key 打官方地址只会拿到 401，
    真拿到了反而说明测的不是官方，基线就不可信。
    """
    key = cli_key
    if not key:
        for env in BASELINE_ENVS:
            if os.environ.get(env):
                key = os.environ[env]
                break
    if not key:
        try:
            import winreg
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Environment") as reg:
                for env in BASELINE_ENVS:
                    try:
                        v, _ = winreg.QueryValueEx(reg, env)
                    except FileNotFoundError:
                        continue
                    if v:
                        key = v
                        break
        except Exception:
            pass
    if not key:
        raise SystemExit("官方直连 Key 未找到：请设置环境变量 %s（不要写在命令行里）"
                         % " / ".join(BASELINE_ENVS))
    return key


# ---------------------------------------------------------------- 基线存档与比对
def _think_sig(thinking):
    """思考证据三态：on（token>0 或有内容块）/ zero（有明细且全 0）/ none（无明细）。"""
    if not thinking:
        return "none"
    tokens = thinking.get("tokens") or {}
    if thinking.get("blocks") or any(v > 0 for v in tokens.values()):
        return "on"
    return "zero" if tokens else "none"


def baseline_record(row):
    """基线只留判定要素：体积小、可入库传递、不含请求体与完整回包。"""
    st = row.get("status_code")
    return {
        "group": row.get("group"), "proto": row.get("proto"), "title": row.get("title"),
        "status_code": st,
        # 200 回包没有「错误指向」这回事，统一记 n/a，避免比对时被响应体里的字眼干扰
        "field_hit": row.get("field_hit", "n/a") if isinstance(st, int) and st >= 400 else "n/a",
        "thinking": _think_sig(row.get("thinking")),
        "verdict": row.get("verdict"),
        "error_text": (row.get("error_text") or "")[:400],
    }


def save_baseline(path, rows, cfg):
    base = {
        "meta": {"script": SCRIPT_TITLE, "version": VERSION,
                 "created_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
                 "url": cfg.get("url"), "model": cfg.get("model"),
                 "stream": bool(cfg.get("stream")), "cases": len(rows),
                 "key_fp": key_fp(cfg.get("key"))},
        "cases": {r["id"]: baseline_record(r) for r in rows},
    }
    d = os.path.dirname(path)
    if d and not os.path.isdir(d):
        os.makedirs(d, exist_ok=True)
    with io.open(path, "w", encoding="utf-8") as f:
        f.write(json.dumps(base, ensure_ascii=False, indent=2))
    return base


def load_baseline(path):
    if not os.path.isfile(path):
        raise SystemExit("基线文件不存在：%s" % path)
    with io.open(path, encoding="utf-8") as f:
        base = json.load(f)
    if not isinstance(base.get("cases"), dict):
        raise SystemExit("基线文件缺少 cases 段：%s" % path)
    return base


def _cmp_4xx(b, row):
    """4xx 用例：状态码 + 错误是否指向被测字段。

    状态码先不同就只报状态码 —— 200 回包里没有「错误指向」这回事，硬比会把
    响应体里凑巧出现的词当成字段命中。
    """
    bits = []
    if b.get("status_code") != row.get("status_code"):
        bits.append("状态码 基线 %s / 实测 %s" % (b.get("status_code"), row.get("status_code")))
    else:
        got = row.get("field_hit", "n/a")
        if b.get("field_hit") != got:
            bits.append("错误指向 基线 %s / 实测 %s" % (b.get("field_hit"), got))
    return bits


def _cmp_200(b, row):
    """200 用例：状态码 + 思考证据三态（缺明细与真 0 不当作一致）。"""
    bits = []
    if b.get("status_code") != row.get("status_code"):
        bits.append("状态码 基线 %s / 实测 %s" % (b.get("status_code"), row.get("status_code")))
    else:
        got = _think_sig(row.get("thinking"))
        if b.get("thinking") != got:
            bits.append("思考证据 基线 %s / 实测 %s" % (b.get("thinking"), got))
    return bits


def compare_rows(rows, base):
    """把实测对到官方基线：align 列写 same / drift / skipped / missing，原判定存 verdict_local。"""
    cases = base["cases"]
    for r in rows:
        r["verdict_local"] = r.get("verdict")
        b = cases.get(r["id"])
        if b is None:
            r["align"], r["align_detail"] = "missing", "基线里没有这条用例"
            continue
        if r.get("verdict") == "BLOCKED" or b.get("verdict") == "BLOCKED":
            r["align"], r["align_detail"] = "skipped", "BLOCKED 用例未发请求，不参与比对"
            continue
        if r.get("group") == "sweep":
            # 扫描组：官方与渠道对同一取值的态度对比，三态而不是「一致/偏离」
            bs, ls = b.get("status_code"), r.get("status_code")
            if bs == ls:
                r["align"], r["align_detail"] = "same", ""
            elif bs == 200 and isinstance(ls, int) and 400 <= ls < 500:
                # 官方静默接受、渠道拒绝：渠道更严格，但对调用方无害（只是多一个 400），
                # 静默处理——不进 DIFF、不进 gate，只在报告里留一行说明。
                r["align"] = "strict"
                r["tolerated"] = True
                r["align_detail"] = ("官方 %s 静默接受，本渠道 %s 拒绝：更严格，静默处理"
                                     % (bs, ls))
            elif isinstance(bs, int) and 400 <= bs < 500 and ls == 200:
                # 官方拒绝、渠道照收：渠道更宽松，这是真偏差（调用方会被静默放行）
                r["align"] = "lenient"
                r["align_detail"] = "官方 %s 拒绝，本渠道 %s 接受：更宽松" % (bs, ls)
                r["verdict"] = "DIFF"
                r["reason"] = "与官方不一致（官方拒绝、本渠道接受 %s）" % ls
            else:
                r["align"] = "drift"
                r["align_detail"] = "状态码 基线 %s / 实测 %s" % (bs, ls)
                r["verdict"] = "ERROR" if r.get("verdict") == "ERROR" else "DIFF"
            continue
        st = b.get("status_code")
        bits = _cmp_4xx(b, r) if isinstance(st, int) and st >= 400 else _cmp_200(b, r)
        if bits:
            r["align"], r["align_detail"] = "drift", "；".join(bits)
            r["verdict"] = "ERROR" if r.get("verdict") == "ERROR" else "DIFF"
            r["reason"] = "与官方基线不一致（%s）；本机判定 %s" % (
                "；".join(bits), r["verdict_local"])
        else:
            r["align"], r["align_detail"] = "same", ""
    return rows


# ---------------------------------------------------------------- 展示
VERDICT_ORDER = {"STILL_400": 0, "DIFF": 1, "ERROR": 2, "INSUFFICIENT": 3,
                 "BLOCKED": 4, "MAP": 5, "SILENCED": 6, "PASS": 7}
SWEEP_ORDER = ("MAP", "ERROR")
GROUP_ORDER = list(GROUPS) + ["sweep", "cover"]
ALIGN_CN = {"same": "一致", "drift": "偏离", "skipped": "跳过", "missing": "缺基线",
            "strict": "更严格(静默)", "lenient": "更宽松"}


def print_table(rows):
    has_align = any("align" in r for r in rows)
    if has_align:
        head = ("用例", "协议", "HTTP", "判定", "对齐", "说明")
        widths = [22, 10, 6, 12, 8, 0]
    else:
        head = ("用例", "协议", "HTTP", "判定", "基线", "说明")
        widths = [22, 10, 6, 12, 10, 0]
    line = "  ".join(h.ljust(w) if w else h for h, w in zip(head, widths))
    print(line)
    print("-" * min(len(line) + 40, 160))
    for r in rows:
        mid = (ALIGN_CN.get(r.get("align"), r.get("align", "n/a"))
               if has_align else r.get("baseline_align", "n/a"))
        cells = [r["id"], r["proto"], str(r.get("status_code")), r["verdict"],
                 mid, (r.get("reason") or "")[:96]]
        print("  ".join(c.ljust(w) if w else c for c, w in zip(cells, widths)))


def summarize(rows):
    cnt = {}
    for r in rows:
        cnt[r["verdict"]] = cnt.get(r["verdict"], 0) + 1
    print("\n汇总：共 %d 条  " % len(rows)
          + "  ".join("%s %d" % (k, cnt[k]) for k in
                      ("PASS", "SILENCED", "STILL_400", "DIFF", "INSUFFICIENT",
                       "BLOCKED", "MAP", "ERROR")
                      if cnt.get(k)))
    if any("align" in r for r in rows):
        acnt = {}
        for r in rows:
            acnt[r["align"]] = acnt.get(r["align"], 0) + 1
        print("与官方基线：" + "  ".join("%s %d" % (ALIGN_CN.get(k, k), acnt[k])
                                    for k in ("same", "strict", "lenient", "drift",
                                              "skipped", "missing")
                                    if acnt.get(k)))
        if acnt.get("strict"):
            print("  更严格（静默处理，不计偏差）：%d 条 —— 官方接受、渠道拒绝"
                  % acnt["strict"])
    diffs = [r for r in rows if r["verdict"] in ("DIFF", "ERROR", "STILL_400")]
    if diffs:
        print("\n需要看的偏差：")
        for r in diffs:
            print("  - %s %s：%s" % (r["id"], r["verdict"], r.get("reason", "")))
    return cnt


# ---------------------------------------------------------------- 自检
def _fake(status, body=None, err=None):
    raw = json.dumps(body, ensure_ascii=False) if body is not None else ""
    return {"status_code": status, "raw": raw, "parsed": body, "error": err,
            "elapsed_ms": 10.0}


def self_test():
    ok = fail = 0

    def chk(name, cond, extra=""):
        nonlocal ok, fail
        if cond:
            ok += 1
            print("  [PASS] %s" % name)
        else:
            fail += 1
            print("  [FAIL] %s %s" % (name, extra))

    print("自检 1：用例表完整性")
    ids = [c["id"] for c in CASES]
    chk("共 23 条用例", len(CASES) == 23, "实际 %d" % len(CASES))
    chk("用例 ID 唯一", len(set(ids)) == len(ids))
    chk("三组齐全（cache 6 / think 14 / tool 3）",
        len([c for c in CASES if c["group"] == "cache"]) == 6
        and len([c for c in CASES if c["group"] == "think"]) == 14
        and len([c for c in CASES if c["group"] == "tool"]) == 3)
    chk("每条都有期望状态码", all(c["expect"].get("status") for c in CASES))
    chk("协议名合法", all(c["proto"] in PROTOS for c in CASES))
    chk("4xx 用例都有官方基线原文",
        all(c.get("baseline") for c in CASES if c["expect"]["status"] >= 400))

    print("\n自检 2：请求体补丁")
    c = [x for x in CASES if x["id"] == "MSG-CACHE-NEG-001"][0]
    p = build_payload(c, "m", False)
    chk("messages 的 cache_control 改到 system[0] 上",
        p["system"][0]["cache_control"]["type"] == "readonly")
    c = [x for x in CASES if x["id"] == "CHAT-CACHE-NEG-002"][0]
    p = build_payload(c, "m", False)
    chk("chat 的 prompt_cache_options 落在顶层",
        p["prompt_cache_options"] == {"mode": "implicit", "ttl": "30M"})
    chk("基础请求体不含缓存字段（除被测用例）",
        "prompt_cache_options" not in build_payload(
            [x for x in CASES if x["id"] == "CHAT-THINK-001"][0], "m", False))
    chk("三协议输出上限键名正确",
        build_payload([x for x in CASES if x["group"] == "tool"][0], "m", False).get(
            "max_output_tokens") == MAX_OUT["tool"])

    print("\n自检 3：4xx 判定")
    c = [x for x in CASES if x["id"] == "CHAT-CACHE-NEG-001"][0]
    r = judge(c, _fake(400, {"error": {"message": "Invalid request: "
                                       "prompt_cache_options.mode: must be implicit "
                                       "or explicit", "type": "invalid_request_error"}}))
    chk("400 且点名字段 → PASS", r["verdict"] == "PASS", r)
    chk("基线一致 → exact", r["baseline_align"] == "exact", r["baseline_align"])
    r = judge(c, _fake(200, {"choices": [{"message": {"content": "ok"}}]}))
    chk("200 静默忽略 → DIFF", r["verdict"] == "DIFF", r)
    r = judge(c, _fake(400, {"error": {"message": "invalid value for field foo"}}))
    chk("400 但错误不指向字段 → DIFF", r["verdict"] == "DIFF", r)
    r = judge(c, _fake(500, {"error": {"message": "boom"}}))
    chk("500 → ERROR", r["verdict"] == "ERROR", r)

    print("\n自检 3b：仅状态码口径（--status-only）")
    r = judge(c, _fake(400, {"error": {"message": "invalid value for field foo"}}),
              status_only=True)
    chk("4xx 未点名字段 + status-only → PASS",
        r["verdict"] == "PASS" and "--status-only" in r["reason"], r)
    r = judge(c, _fake(400, {"error": {"message": "The request is invalid"}}),
              status_only=True)
    chk("4xx 通用报错 + status-only → PASS", r["verdict"] == "PASS", r)
    r = judge(c, _fake(200, {"choices": [{"message": {"content": "ok"}}]}),
              status_only=True)
    chk("期望 4xx 实测 200 + status-only → 仍 DIFF", r["verdict"] == "DIFF", r)
    r = judge(c, _fake(429, {"error": {"message": "rate limited"}}), status_only=True)
    chk("同属 4xx 但码不同 → PASS 且在说明里标注",
        r["verdict"] == "PASS" and "同属 4xx" in r["reason"], r)
    off_so = C("SELFTEST-OFF-SO", "think", "chat", "status-only 不影响 200 侧证据校验",
               [], {"status": 200, "field": None, "thinking": THINK_OFF})
    r = judge(off_so, _fake(200, {"usage": {"completion_tokens_details":
                                            {"reasoning_tokens": 88}},
                              "choices": [{"message": {"content": "ok"}}]}),
              status_only=True)
    chk("status-only 不影响思考证据（有思考仍 DIFF）", r["verdict"] == "DIFF", r)

    print("\n自检 4：思考开关判定")
    on = [x for x in CASES if x["id"] == "CHAT-THINK-001"][0]
    r = judge(on, _fake(200, {"usage": {"completion_tokens_details":
                                       {"reasoning_tokens": 138}},
                          "choices": [{"message": {"content": "ok"}}]}))
    chk("期望开 + 思考 token>0 → PASS", r["verdict"] == "PASS", r)
    r = judge(on, _fake(200, {"choices": [{"message": {"content": "ok"}}]}))
    chk("期望开 + 无任何证据 → DIFF", r["verdict"] == "DIFF", r)
    r = judge(on, _fake(200, {"choices": [{"message": {"reasoning_content": "想一下"}}]}))
    chk("期望开 + 只有思考内容块 → PASS", r["verdict"] == "PASS", r)

    off = C("SELFTEST-OFF", "think", "chat", "严格关闭口径（用例表已改用 off_or_absent，这里只测判定器）",
            [], {"status": 200, "field": None, "thinking": THINK_OFF})
    r = judge(off, _fake(200, {"choices": [{"message": {"content": "ok"}}]}))
    chk("期望关 + 无明细 → INSUFFICIENT", r["verdict"] == "INSUFFICIENT", r)
    r = judge(off, _fake(200, {"usage": {"completion_tokens_details":
                                        {"reasoning_tokens": 0}},
                          "choices": [{"message": {"content": "ok"}}]}))
    chk("期望关 + 明细为 0 → PASS", r["verdict"] == "PASS", r)
    r = judge(off, _fake(200, {"usage": {"completion_tokens_details":
                                        {"reasoning_tokens": 88}},
                          "choices": [{"message": {"content": "ok"}}]}))
    chk("期望关 + 实测有思考 → DIFF", r["verdict"] == "DIFF", r)

    oa = [x for x in CASES if x["id"] == "CHAT-THINK-005"][0]
    r = judge(oa, _fake(200, {"choices": [{"message": {"content": "ok"}}]}))
    chk("off_or_absent + 无明细 → PASS（官方同表现）", r["verdict"] == "PASS", r)
    r = judge(oa, _fake(200, {"usage": {"completion_tokens_details":
                                        {"reasoning_tokens": 0}},
                          "choices": [{"message": {"content": "ok"}}]}))
    chk("off_or_absent + 明细为 0 → PASS", r["verdict"] == "PASS", r)
    r = judge(oa, _fake(200, {"usage": {"completion_tokens_details":
                                        {"reasoning_tokens": 64}},
                          "choices": [{"message": {"content": "ok"}}]}))
    chk("off_or_absent + 实测有思考 → DIFF", r["verdict"] == "DIFF", r)

    neutral = [x for x in CASES if x["id"] == "MSG-THINK-003"][0]
    r = judge(neutral, _fake(200, {"content": [{"type": "text", "text": "ok"}]}))
    chk("中立用例 200 → PASS", r["verdict"] == "PASS", r)

    print("\n自检 5：流式解析")
    sse = ('event: message_start\ndata: {"type":"message_start"}\n\n'
           'event: content_block_start\ndata: {"type":"content_block_start",'
           '"content_block":{"type":"thinking"}}\n\n')
    r = judge(off, {"status_code": 200, "raw": sse, "parsed": None, "error": None})
    chk("流式里出现 thinking 块 → 判为有思考（DIFF）", r["verdict"] == "DIFF", r)

    print("\n自检 6：掩码与端点")
    chk("endpoint 拼装（去重 /v1）",
        endpoint("https://gw.example.com/v1", "chat")
        == "https://gw.example.com/v1/chat/completions", endpoint("https://x/v1", "chat"))
    chk("messages 走 /v1/messages",
        endpoint("https://gw.example.com", "messages").endswith("/v1/messages"))
    chk("掩码后不含真实域名",
        "example.com" not in mask_cfg({"url": "https://gw.example.com", "key": "sk-x",
                                       "channel": "408"})["url"])
    chk("Key 指纹不泄露明文", "sk-" not in key_fp("sk-abc"))

    print("\n自检 7：基线存档与比对")
    import copy
    tmp = os.path.join("_tasks", "_selftest_baseline.json")
    if not os.path.isdir("_tasks"):
        tmp = "_selftest_baseline.json"
    row4 = {"id": "CHAT-CACHE-NEG-001", "group": "cache", "proto": "chat",
            "title": "t", "status_code": 400, "field_hit": "full",
            "thinking": None, "verdict": "PASS", "error_text": "Invalid request: x"}
    row2 = {"id": "CHAT-THINK-001", "group": "think", "proto": "chat", "title": "t",
            "status_code": 200, "field_hit": "n/a",
            "thinking": {"tokens": {"reasoning_tokens": 138}, "blocks": []},
            "verdict": "PASS", "error_text": ""}
    saved = save_baseline(tmp, [row4, row2], {"url": "https://api.moonshot.cn",
                                              "model": "m", "key": "sk-official", "stream": False})
    back = load_baseline(tmp)
    chk("基线落盘后可读回", back["cases"]["CHAT-CACHE-NEG-001"]["status_code"] == 400)
    chk("基线不存明文 Key", "sk-" not in json.dumps(saved, ensure_ascii=False))
    chk("思考证据三态：有 token → on",
        _think_sig({"tokens": {"reasoning_tokens": 5}, "blocks": []}) == "on")
    chk("思考证据三态：明细全 0 → zero",
        _think_sig({"tokens": {"reasoning_tokens": 0}, "blocks": []}) == "zero")
    chk("思考证据三态：无明细 → none", _think_sig(None) == "none")

    def _cmp_rows(base_row_list, probe):
        rs = compare_rows([copy.deepcopy(probe)], {"cases": {
            r["id"]: baseline_record(r) for r in base_row_list}})
        return rs[0]

    r = _cmp_rows([row4], row4)
    chk("与基线完全一致 → align=same 且保留原判定",
        r["align"] == "same" and r["verdict"] == "PASS", r["align"])
    probe = copy.deepcopy(row4)
    probe.update({"status_code": 200, "field_hit": "n/a", "verdict": "DIFF"})
    r = _cmp_rows([row4], probe)
    chk("基线 400 实测 200 → align=drift", r["align"] == "drift", r["align"])
    chk("drift 说明里写明双方状态码", "基线 400" in r["align_detail"]
        and "实测 200" in r["align_detail"], r["align_detail"])
    probe = copy.deepcopy(row4)
    probe.update({"field_hit": "none", "verdict": "DIFF"})
    r = _cmp_rows([row4], probe)
    chk("400 但错误不指向字段 → align=drift", r["align"] == "drift", r["align"])

    r = _cmp_rows([row2], row2)
    chk("200 且思考证据相同 → align=same", r["align"] == "same", r["align"])
    probe = copy.deepcopy(row2)
    probe.update({"thinking": {"tokens": {}, "blocks": []}, "verdict": "INSUFFICIENT"})
    r = _cmp_rows([row2], probe)
    chk("基线有思考、实测无明细 → drift（缺明细不等于 0）",
        r["align"] == "drift" and "none" in r["align_detail"], r["align_detail"])
    probe = copy.deepcopy(row2)
    probe.update({"thinking": {"tokens": {"reasoning_tokens": 0}, "blocks": []},
                  "verdict": "PASS"})
    r = _cmp_rows([row2], probe)
    chk("基线 on、实测 zero → drift", r["align"] == "drift", r["align"])

    blocked = {"id": "MSG-THINK-004", "group": "think", "proto": "messages",
               "title": "t", "status_code": None, "field_hit": "n/a",
               "thinking": None, "verdict": "BLOCKED", "error_text": ""}
    r = _cmp_rows([blocked], blocked)
    chk("BLOCKED 用例 → align=skipped，不参与比对", r["align"] == "skipped", r["align"])
    r = _cmp_rows([row4], {"id": "NOPE", "verdict": "PASS", "status_code": 400,
                           "field_hit": "full", "thinking": None})
    chk("基线里没有的用例 → align=missing", r["align"] == "missing", r["align"])
    try:
        os.remove(tmp)
    except OSError:
        pass

    print("\n自检 8：官方口径回填（accept / 温度限制）")
    acc = [x for x in CASES if x["id"] == "MSG-CACHE-NEG-001"][0]
    r = judge(acc, _fake(200, {"content": [{"type": "text", "text": "ok"}]}))
    chk("accept 用例 200 → PASS", r["verdict"] == "PASS", r)
    r = judge(acc, _fake(400, {"error": {"message":
                                         "cache_control.type: must be ephemeral"}}))
    chk("accept 用例 400 → DIFF（与官方不一致）", r["verdict"] == "DIFF", r)
    chk("官方照常接受的用例不再带 4xx 基线",
        not acc.get("baseline") and acc["expect"].get("accept") is True)

    tc = temp_cases("kimi-k3.1-pro")
    chk("温度用例 5 条（思考开 / 思考关 / omit）", len(tc) == 5, len(tc))
    chk("思考开允许 1.0", tc[0]["sets"][0][1] == 1.0, tc[0]["sets"])
    chk("思考开传 0.6 → 期望 400", tc[1]["expect"]["status"] == 400, tc[1]["expect"])
    chk("思考关注入 thinking.type=disabled",
        ("thinking", {"type": "disabled"}) in tc[2]["sets"], tc[2]["sets"])
    chk("思考关允许 0.6", tc[2]["sets"][1][1] == 0.6, tc[2]["sets"])
    chk("思考关传 1.0 → 期望 400 且点名 0.6 允许",
        tc[3]["expect"]["status"] == 400
        and "only 0.6 is allowed" in tc[3]["expect"]["msg_contains"][0], tc[3]["expect"])
    chk("TEMP-OMIT 不带 temperature", tc[4]["sets"][0][1] is MISSING)
    chk("温度规则与模型名无关",
        len({len(temp_cases(m)) for m in ("kimi-k3", "kimi-k3.1-pro", "", None)}) == 1)
    r = judge(tc[1], _fake(400, {"error": {"message":
                                           "invalid temperature: only 1 is allowed "
                                           "for this model"}}))
    chk("思考开传 0.6 且点名 only 1 → PASS", r["verdict"] == "PASS", r)
    r = judge(tc[1], _fake(400, {"error": {"message":
                                           "invalid temperature: only 0.6 is allowed "
                                           "for this model"}}))
    chk("400 但点名的允许值不符 → DIFF", r["verdict"] == "DIFF", r)
    r = judge(tc[3], _fake(200, {"choices": [{"message": {"content": "ok"}}]}))
    chk("思考关传 1.0 却 200 → DIFF", r["verdict"] == "DIFF", r)
    chk("all_cases 带上温度组", len(all_cases("kimi-k3.1-pro")) == len(CASES) + 5)

    # ---- 自检 9：参数覆盖扫描 ----
    print("\n自检 9：参数覆盖扫描（--sweep）")
    sw = sweep_cases()
    chk("扫描用例 25 条", len(sw) == 25, len(sw))
    chk("扫描用例 ID 唯一", len({c["id"] for c in sw}) == len(sw))
    chk("三组齐备（type 8 / ttl 8 / eff 9）",
        (sum(1 for c in sw if c["id"].startswith("SWEEP-TYPE")) == 8
         and sum(1 for c in sw if c["id"].startswith("SWEEP-TTL")) == 8
         and sum(1 for c in sw if c["id"].startswith("SWEEP-EFF")) == 9),
        [c["id"] for c in sw])
    chk("type 覆盖含 null 与空串",
        any(c["title"] == "cache_control.type=None" for c in sw)
        and any(c["title"] == "cache_control.type=''" for c in sw))
    chk("ttl 覆盖含数字与空串",
        any("ttl=3600" in c["title"] for c in sw)
        and any("ttl=''" in c["title"] for c in sw))
    chk("effort 覆盖 off/xhigh/max", all(any("='%s'" % v in c["title"] for c in sw)
                                        for v in ("off", "xhigh", "max")))
    om = {c["id"]: c for c in sw}
    chk("省略字段的用例确实不带该键",
        "type" not in om["SWEEP-TYPE-07"]["sets"][0][1]
        and "ttl" not in om["SWEEP-TTL-08"]["sets"][0][1])
    r = judge(sw[0], _fake(200, {"id": "x"}))
    chk("200 → MAP 接受", r["verdict"] == "MAP" and "接受" in r["reason"], r)
    r = judge(sw[0], _fake(400, {"error": {"message":
                                           'cache_control.type must be "ephemeral"'}}))
    chk("400 → MAP 拒绝并留错误原文",
        r["verdict"] == "MAP" and "拒绝" in r["reason"] and "ephemeral" in r["reason"], r)
    r = judge(sw[0], _fake(503, None))
    chk("503 → ERROR", r["verdict"] == "ERROR", r)
    chk("pick_cases 默认不含扫描组",
        not any(c["group"] == "sweep" for c in pick_cases(GROUPS, None, False, "kimi-k3")))
    sw_only = pick_cases(("sweep",), None, False, "kimi-k3", True)
    chk("pick_cases --only sweep 只出扫描组",
        len(sw_only) == 25 and {c["group"] for c in sw_only} == {"sweep"},
        [len(sw_only), sorted({c["group"] for c in sw_only})])

    # 比对矩阵：接受 / 拒绝 / 未跑
    p1 = os.path.join("_tasks", "_selftest_sweep_a.json")
    p2 = os.path.join("_tasks", "_selftest_sweep_b.json")
    ak = {"verdict": "MAP", "status_code": 200, "group": "sweep"}
    rj = {"verdict": "MAP", "status_code": 400, "group": "sweep"}
    rows_a = [dict(ak, id="SWEEP-TTL-02", title="cache_control.ttl='1h'"),
              dict(rj, id="SWEEP-TTL-03", title="cache_control.ttl='30m'")]
    rows_b = [dict(rj, id="SWEEP-TTL-02", title="cache_control.ttl='1h'")]
    ok_io = True
    try:
        for path, rows in ((p1, rows_a), (p2, rows_b)):
            with io.open(path, "w", encoding="utf-8") as f:
                json.dump({"meta": {"channel": os.path.basename(path)},
                           "rows": rows}, f, ensure_ascii=False)
        buf = io.StringIO()
        old = sys.stdout
        sys.stdout = buf
        try:
            n = compare_sweep([p1, p2])
        finally:
            sys.stdout = old
        text = buf.getvalue()
    except Exception as e:  # noqa: BLE001
        ok_io, n, text = False, -1, str(e)
    finally:
        for path in (p1, p2):
            if os.path.exists(path):
                os.remove(path)
    chk("比对矩阵：分歧计数正确（1 条接受/拒绝相反）", ok_io and n == 1, (ok_io, n))
    chk("比对矩阵：未跑的取值记「—」",
        ok_io and "—" in text and "接受" in text and "拒绝" in text)

    # ---- 自检 10：扫描组对官方基线的三态（更严格静默 / 更宽松偏差 / 一致） ----
    print("\n自检 10：参数覆盖的官方基线对比")

    def _swrow(i, st, grp="sweep"):
        return {"id": i, "group": grp, "proto": "messages", "title": i,
                "status_code": st, "verdict": "MAP", "reason": ""}

    def _bcase(st):
        return {"status_code": st, "field_hit": "n/a", "thinking": "none",
                "verdict": "MAP"}

    srows = [_swrow("SWEEP-TTL-02", 400), _swrow("SWEEP-TTL-03", 200),
             _swrow("SWEEP-TTL-04", 200)]
    sbase = {"cases": {"SWEEP-TTL-02": _bcase(200), "SWEEP-TTL-03": _bcase(400),
                       "SWEEP-TTL-04": _bcase(200)}}
    compare_rows(srows, sbase)
    chk("官方 200 渠道 400 → 更严格但静默（判定仍 MAP）",
        srows[0]["align"] == "strict" and srows[0]["verdict"] == "MAP"
        and srows[0].get("tolerated") is True, srows[0])
    chk("官方 400 渠道 200 → 更宽松，判 DIFF",
        srows[1]["align"] == "lenient" and srows[1]["verdict"] == "DIFF", srows[1])
    chk("双方都 200 → 一致", srows[2]["align"] == "same", srows[2])
    fixed = {"id": "CHAT-CACHE-NEG-001", "group": "cache", "proto": "chat",
             "status_code": 200, "verdict": "DIFF", "field_hit": "n/a"}
    compare_rows([fixed], {"cases": {"CHAT-CACHE-NEG-001": {"status_code": 400,
                                                            "field_hit": "n/a"}}})
    chk("非扫描组不吃三态，仍按状态码判偏离",
        fixed["align"] == "drift" and fixed["verdict"] == "DIFF", fixed)
    buf2 = io.StringIO()
    old2 = sys.stdout
    sys.stdout = buf2
    try:
        summarize(srows)
    finally:
        sys.stdout = old2
    chk("汇总单列「更严格（静默处理」", "更严格（静默处理" in buf2.getvalue(),
        buf2.getvalue()[:160])

    # ---- 自检 11：参数覆盖验收（--cover）与推荐覆盖规则 ----
    print("\n自检 11：参数覆盖验收（--cover）")
    cv = cover_cases("kimi-k3.1-pro")
    chk("验收集 9 条（cache 4 / temp 2 / tool 3）", len(cv) == 9, "实际 %d" % len(cv))
    chk("验收集只收「不带覆盖会 4xx」的用例",
        all(c["expect"]["status"] == 200 and c.get("cover_of") for c in cv))
    chk("官方本就 200 的 messages 静默用例被排除",
        "MSG-CACHE-NEG-001" not in {c["cover_of"] for c in cv})
    chk("覆盖后 200 → SILENCED",
        judge(cv[0], _fake(200, {"id": "x", "usage": {}}))["verdict"] == "SILENCED")
    chk("覆盖后仍 400 → STILL_400",
        judge(cv[0], _fake(400, None, "invalid temperature: only 1 is allowed"))["verdict"]
        == "STILL_400")
    chk("覆盖后 503 → ERROR", judge(cv[0], _fake(503, None, "busy"))["verdict"] == "ERROR")
    rules = override_payload()
    chk("推荐规则是 operations DSL 且每条都带 path/mode",
        isinstance(rules.get("operations"), list) and rules["operations"]
        and all(r.get("path") and r.get("mode") for r in rules["operations"]),
        rules)
    chk("规则覆盖全部验收集用例",
        {c["cover_of"] for c in cv} <= {i for ids in OVERRIDE_COVERS.values() for i in ids},
        sorted({c["cover_of"] for c in cv} - {i for ids in OVERRIDE_COVERS.values()
                                              for i in ids}))
    chk("默认 delete 语义（不改写客户端合法值）",
        all(r["mode"] == "delete" for r in rules["operations"]),
        [r["mode"] for r in rules["operations"]])
    chk("覆盖规则 JSON 可序列化且不含 Key", "sk-" not in json.dumps(rules))

    print("\n自检结果：%d 通过 / %d 失败" % (ok, fail))
    return 0 if fail == 0 else 1


# ---------------------------------------------------------------- main
def main(argv):
    ap = argparse.ArgumentParser(
        description="%s v%s —— 三协议缓存参数与思考开关对齐验收" % (SCRIPT_TITLE, VERSION))
    ap.add_argument("--url", help="网关地址，如 https://pinducloud.com.cn")
    ap.add_argument("--model", help="模型名，如 kimi-k3")
    ap.add_argument("--key", help="Key（不推荐：优先用环境变量 YUJIAN_API_KEY）")
    ap.add_argument("--channel", help="渠道号：拼成 sk-xxx-<渠道号> 强制路由")
    ap.add_argument("--only", help="只跑某些组：cache / think / tool / temp / sweep / cover，逗号分隔")
    ap.add_argument("--case", help="只跑指定用例 ID，逗号分隔")
    ap.add_argument("--stream", action="store_true", help="用流式发（默认非流式）")
    ap.add_argument("--workers", type=int, default=4)
    ap.add_argument("--timeout", type=int, default=60)
    ap.add_argument("--out", help="结果 JSON 路径（默认 reports/_yujian_cache_<时间>.json）")
    ap.add_argument("--mask", action="store_true", help="输出里对域名 / 渠道号打码")
    ap.add_argument("--gate", action="store_true",
                    help="CI 闸门口径：出现 DIFF / INSUFFICIENT 时退出码非零（默认只在传输故障时为非零）")
    ap.add_argument("--status-only", action="store_true",
                    help="判定只比状态码：期望 4xx 的用例只要也被 4xx 拒绝就 PASS，"
                         "不要求错误报文点名字段 / 含指定措辞（200 侧的思考证据校验不受影响）")
    ap.add_argument("--allow-blocked", action="store_true", help="允许跑标 BLOCKED 的用例")
    ap.add_argument("--sweep", action="store_true",
                    help="附带参数覆盖扫描（25 条：cache_control.type 8 / ttl 8、reasoning_effort 9 取值）")
    ap.add_argument("--compare", metavar="A.json,B.json",
                    help="不发请求，只把多份扫描结果并排比对（取值 × 渠道 的接受/拒绝矩阵）")
    ap.add_argument("--official", action="store_true",
                    help="官方直连预设：url / model 用官方默认（%s / %s），Key 取 %s"
                         % (OFFICIAL_URL, OFFICIAL_MODEL, " / ".join(BASELINE_ENVS)))
    ap.add_argument("--save-baseline", metavar="PATH",
                    help="把本次结果存成基线文件（供 --baseline 复用）")
    ap.add_argument("--baseline", metavar="PATH",
                    help="用外部基线（官方直连跑出来的）比对，判定改为「与基线一致 / 偏离」")
    ap.add_argument("--cover", action="store_true",
                    help="参数覆盖验收：只跑「不带覆盖会 4xx」的用例，期望被渠道 param_override 静默成 200")
    ap.add_argument("--emit-override", metavar="PATH", nargs="?", const="",
                    help="不发请求，只输出推荐的 param_override 规则（粘到 NewAPI 渠道设置 → 参数覆盖）")
    ap.add_argument("--self-test", action="store_true", help="离线自检，不联网")
    args = ap.parse_args(argv)

    if args.self_test:
        return self_test()

    if args.emit_override is not None:
        emit_override(args.emit_override or None)
        return 0

    if args.compare:
        paths = [p.strip() for p in args.compare.split(",") if p.strip()]
        if len(paths) < 2:
            print("错误：--compare 至少给两份结果 JSON")
            return 2
        return 0 if compare_sweep(paths) >= 0 else 1

    if args.official:
        args.url = args.url or OFFICIAL_URL
        args.model = args.model or OFFICIAL_MODEL
        if args.channel:
            print("错误：--official 与 --channel 互斥（官方直连不走渠道路由）")
            return 2

    if not args.url or not args.model:
        ap.print_help()
        print("\n错误：--url 与 --model 必填（或用 --official / --self-test）")
        return 2

    groups = set(GROUPS)
    want = None
    if args.only:
        want = {g.strip().lower() for g in args.only.split(",") if g.strip()}
        bad = want - set(GROUPS) - {"sweep", "cover"}
        if bad:
            print("错误：--only 只接受 %s/sweep/cover" % "/".join(GROUPS))
            return 2
        groups = set(want)
    elif args.sweep:
        groups = set(GROUPS) | {"sweep"}
    elif args.cover:
        groups = {"cover"}

    with_sweep = "sweep" in groups
    with_cover = "cover" in groups or args.cover

    cases = pick_cases(groups, args.case.split(",") if args.case else None,
                       args.allow_blocked, args.model, with_sweep, with_cover)
    if not cases:
        print("错误：没有匹配的用例")
        return 2

    key = resolve_official_key(args.key) if args.official else resolve_key(args.key, args.channel)
    cfg = {"url": args.url, "model": args.model, "key": key,
           "channel": args.channel, "stream": bool(args.stream),
           "timeout": args.timeout, "allow_blocked": args.allow_blocked,
           "status_only": bool(args.status_only)}

    base = load_baseline(args.baseline) if args.baseline else None

    print("%s v%s" % (SCRIPT_TITLE, VERSION))
    print("网关 %s ｜ 模型 %s ｜ 渠道 %s ｜ 模式 %s ｜ 用例 %d 条 ｜ 并发 %d"
          % (args.url, args.model, args.channel or "-",
             "流式" if args.stream else "非流式", len(cases), args.workers))
    print("Key 指纹 %s（明文不入日志）" % key_fp(key))
    if args.status_only:
        print("判定口径：仅状态码（--status-only：4xx 用例不校验报错文案；200 侧仍校验思考证据）")
    if base:
        m = base.get("meta") or {}
        print("基线 %s（%s ｜ %s ｜ %s 条 ｜ 建于 %s）"
              % (args.baseline, m.get("url"), m.get("model"),
                 m.get("cases"), m.get("created_at")))
    else:
        print("官方基线：Kimi 官方直连 2026-12-01 三协议实测报告")
    print("")

    t0 = time.time()
    rows = []
    with ThreadPoolExecutor(max_workers=max(1, args.workers)) as pool:
        futures = {pool.submit(run_case, c, cfg): c for c in cases}
        for fut, c in futures.items():
            try:
                rows.append(fut.result())
            except Exception as e:
                rows.append({"id": c["id"], "group": c["group"], "proto": c["proto"],
                             "title": c["title"], "status_code": None,
                             "verdict": "ERROR", "reason": "执行异常 %s" % e,
                             "baseline_align": "n/a"})
    if args.save_baseline:
        saved = save_baseline(args.save_baseline, rows, cfg)
        print("基线已写入 %s（%d 条，Key 只留指纹 %s）"
              % (args.save_baseline, len(saved["cases"]), key_fp(key)))

    if base:
        compare_rows(rows, base)

    rows.sort(key=lambda r: (GROUP_ORDER.index(r["group"])
                             if r["group"] in GROUP_ORDER else 99,
                             VERDICT_ORDER.get(r["verdict"], 9),
                             r["id"]))
    print_table(rows)
    cnt = summarize(rows)

    out = args.out or ("reports/_yujian_cache_%s.json"
                       % time.strftime("%Y%m%d_%H%M%S"))
    cfg_pub = {k: v for k, v in cfg.items() if k != "key"}
    cfg_pub = mask_cfg(cfg_pub) if args.mask else cfg_pub
    cfg_pub["key_fp"] = key_fp(key)
    meta = dict(version=VERSION, script=SCRIPT_TITLE,
                started_at=time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(t0)),
                elapsed_s=round(time.time() - t0, 2),
                baseline="官方三协议实测报告 2026-12-01",
                cases_declared=len(cases), counts=cnt,
                stream=bool(args.stream), status_only=bool(args.status_only))
    if base:
        bm = base.get("meta") or {}
        meta["baseline_ref"] = {"path": args.baseline, "created_at": bm.get("created_at"),
                                "url": bm.get("url"), "model": bm.get("model")}
    if args.save_baseline:
        meta["baseline_saved"] = args.save_baseline
    payload = {"meta": meta, "config": cfg_pub, "results": rows}
    d = os.path.dirname(out)
    if d and not os.path.isdir(d):
        os.makedirs(d, exist_ok=True)
    with io.open(out, "w", encoding="utf-8") as f:
        f.write(json.dumps(payload, ensure_ascii=False, indent=2))
    print("\n结果已写入 %s（耗时 %.1fs）" % (out, time.time() - t0))

    # 退出码语义：区分「脚本跑挂」和「测出偏差」
    #   0 正常跑完并落盘（含 DIFF/INSUFFICIENT —— 那是结论，不是脚本故障）
    #   1 只有传输层故障或 5xx（ERROR），本次测量不可信
    #   2 参数错误（在 main 开头返回）
    # --gate 打开后按 CI 闸门口径：DIFF/INSUFFICIENT 也让退出码非零
    if cnt.get("ERROR", 0):
        return 1
    if args.gate and (cnt.get("DIFF", 0) + cnt.get("INSUFFICIENT", 0)
                      + cnt.get("STILL_400", 0)):
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))



