# -*- coding: utf-8 -*-
"""pindu_<渠道号>_cache_write_test —— 多渠道缓存写入功能测试
(kimi-k3.1-pro / 三协议 / 流式与非流式 / 5m 与 1h 双档位)

功能
====
【功能一】渠道选择：支持多渠道批量测，也支持单渠道单独测
    --channels 421 424 432   多渠道路径
    --channels 432           单渠道路径

【功能二】参数放行验证（每渠道 7 项，全部并发）
    messages.implicit     正常请求应 200 放行
    responses.implicit    正常请求应 200 放行
    responses.readonly    非法枚举应 400
    responses.bogus_mode  非法枚举对照应 400
    chat.implicit         正常请求应 200 放行
    chat.readonly         非法枚举应 400
    chat.bogus_mode       非法枚举对照应 400
    注：messages 协议只测「正常请求是否 200 放行」。prompt_cache_options 是
    OpenAI（GPT-5.6+ explicit cache breakpoints）的请求级字段，Anthropic
    Messages 规范里没有这个字段（该协议用 cache_control），跨协议网关对非本
    协议字段静默忽略是正确行为（LiteLLM：\"For other providers, it will be
    ignored.\"），故在 messages 上判非法枚举 400 不是准入项。

【功能三】缓存写入功能验证（三协议 × {流式, 非流式} × {5m 档, 1h 档}）
    每个组合跑三轮请求：cold（首次写）→ warm（同前缀第二次读）→ warm2（紧接着
    第三次，热读热写），把 **完整响应头** 与 **usage 原文** 全部落盘，验证：
      a) 响应头 Msh-Usage-Cache-Write-Tokens-5m / -1h 是否存在、取值多少
      b) usage 中是否存在 5m / 1h 的档位区分字段（递归搜 key 含 5m/1h 的路径）
      c) 冷启动写入量 write、热请求读取量 read（判断缓存到底有没有写）
      d) 第三轮（热读热写）：是否**连续命中**（read>0）且**不重复计费**（write=0）；
         write>0 说明同一前缀被重复按写入计费，read=0 说明命中不稳定

  输入输出规模：
      * 输入（缓存前缀）默认 ≈513 token，用 --prefix-tokens 调整；
      * 输出统一 64 token（三协议、流式与非流式一致），用 --max-out 调整。
      * 513 token 输入是刻意构造的**短输入对照**，用于核对「缓存写入量 / 读取量
        是否会超过总输入」这类计数一致性问题。实测（2026-11-17，渠道 421）
        该规模仍能建立缓存：前缀 498 token → 冷写 512、热读 512，属接近 1:1
        的边界场景，比 1700 输入写 1536 更容易撞出计数矛盾。

  历史上把输出压到 1 token 时的实测副作用（2026-11-17 渠道 421 / kimi-k3.1-pro，
  仅作参考；默认已改为 64 token，不受影响）：
      * messages / 流式：**拿不到缓存写入量**。usage 只到 message_start 就结束，
        message_delta 事件不产生，cache_creation 缺失，usage_source 会显示
        `sse.message_start`。若需在这种极限输出下取证，用
        `--max-out-stream-messages 32` 单独放宽（脚本保留了这个开关）。
      * responses：上游要求 `max_output_tokens > 16`，输出=1 会被 400 拒绝
        （`max_output_tokens must be greater than 16`），4 个 responses 场景全部
        测不到缓存。故意跑输出=1 的对照时，请预期这 4 个场景 400。
      * chat / messages / responses 的非流式臂：输出=1 不影响 usage 取证。

  时效性验证：
      * 5m 档：写完后 **不等待**，立即读 —— 验证 5 分钟内可命中。
      * 1h 档：写完后 **等待 330 秒**（超过 5m 档实测有效期 301~302s）再读。
        判定只看**档位证据**：`cache_creation.ephemeral_1h_input_tokens` 或
        `Msh-Usage-Cache-Write-Tokens-1h` > 0 才算 1h 档真的建立；
        「等过 5m 有效期后仍命中」只能当 1h **存活**的佐证 —— 5m 桶实测常常
        活过 300s，单凭「仍命中」会把 5m 桶当成 1h（历史误判）。
        等待时长可用 --wait-1h 调整（默认 330）。

【功能四】变分支：先写入，再用 1h 档对同一前缀**再写一次**（--only upgrade）
  功能三测的是「同一档位冷写 → 热读」，功能四测的是「换档位再写」：
      R1 写入   —— 以 5m 档写前缀 P，建立 5m 缓存块；
      R2 再写   —— **紧接着**（不等待）以 1h 档对同一前缀 P 再发一次写请求；
                   看 1h 桶到底有没有真的建立，还是被静默降级成 5m；
                   同时看这次再写是命中已有 5m 块，还是又按写入计费一遍；
      R3 复读   —— 等待 --wait-1h 秒（默认 330s，已超过 5m 块实测有效期）后仍以
                   1h 档读 P：读得到 = 1h 桶真实存活；读不到 = 1h 未存活。
  判定口径（与功能三一致，不放宽）：
      1h 建立 = R2 响应头 Msh-Usage-Cache-Write-Tokens-1h > 0
               或 R2 usage.cache_creation.ephemeral_1h_input_tokens > 0
      「等过 5m 有效期后仍命中」只能当 1h **存活**的佐证，不能单独当 1h **建立**的证据。
  三个协议 × 流式/非流式 = 6 个场景，共 18 请求，总耗时 ≈ 等待时长 + 3 次请求。

设计要点
========
  * 长文本统一放 system（缺陷单原始结构）。缓存前缀默认 ≈513 token 的短前缀，
    用于计数一致性探测；部分上游要求 ≥1024 token 才建缓存，若要验证大前缀下的
    写入行为，显式指定 `--prefix-tokens 1600`。
  * **前缀必须动态随机**：每次场景生成独立随机正文 + 前置随机 nonce，避免与历史
    测试或其他渠道已写入的前缀发生碰撞 —— 固定长文会让「冷启动」直接命中缓存，
    导致冷/热对比完全失效（历史踩坑）。
  * 同一场景内 cold 与 warm 必须使用**完全相同**的前缀，否则读不到刚写入的缓存。
  * include_usage=false 时网关不返回 usage 块属协议预期，本脚本的流式臂统一用
    include_usage=true，保证 usage 能拿到，便于核对档位字段。
  * 渠道定点：使用 NewAPI pinned key（sk-xxx-<渠道号>）强制路由到目标渠道。

用法
====
  python scripts/pindu_cache_write_test.py --channels 421 424 432 --workers 24
  python scripts/pindu_cache_write_test.py --channels 432 --only field --repeat 2
  python scripts/pindu_cache_write_test.py --channels 432 --wait-1h 330 --ttls 1h
  python scripts/pindu_cache_write_test.py --channels 421 424 432 --only mode
  python scripts/pindu_cache_write_test.py --channels 424 --only field --prefix-tokens 1600
  python scripts/pindu_cache_write_test.py --channels 421 --max-out 32
  python scripts/pindu_cache_write_test.py --channels 455 --only upgrade --wait-1h 330

并发模型
========
  两阶段全并发（这是关键，否则串行跑会被等待时间拖死）：
    阶段一 —— 所有场景（功能二 + 功能三各组合）的**冷写请求**一次性并发发出；
    阶段二 —— 每个场景按「自身冷写结束时刻 + 该档位等待时长」到点并发热读，
               热读之后再紧接着发第三轮 warm2（热读热写）。
  于是无论多少场景、等待多久，总耗时 ≈ 单次请求耗时 × 3 + 最长等待时长，
  而不是「场景数 × 等待时长」。--workers 控制同时在途的请求数上限。
输出
====
  reports/_pindu_cache_write_<channels>.json
"""
import argparse
import hashlib
import json
import os
import random
import sys
import threading
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
try:
    import site_creds
except Exception:
    site_creds = None

_HERE = os.path.dirname(os.path.abspath(__file__))
# 输出目录定位：仓库内运行时脚本在 scripts/ 下，输出到仓库根的 reports/；
# 打包后独立运行（上一级没有 reports/）时回落到脚本同级 reports/，
# 避免把结果写到自己控制范围之外。可用环境变量 CACHE_WRITE_OUT_DIR 强制指定。
_PARENT = os.path.dirname(_HERE)
ROOT = os.environ.get("CACHE_WRITE_ROOT") or (
    _PARENT if os.path.isdir(os.path.join(_PARENT, "reports")) else _HERE)
GATEWAY = "https://pinducloud.com.cn"
MODEL = "kimi-k3.1-pro"      # 默认模型；可用 --model 覆盖（如渠道 369 为 kimi-k3）
MAX_OUT = 64                 # 默认输出上限（三协议、流式与非流式统一 64 token）
MAX_OUT_STREAM_MESSAGES = None  # None = 与 MAX_OUT 一致；可用 --max-out-stream-messages 单独放宽
PREFIX_TOKENS = 513          # 默认输入（缓存前缀）目标长度，单位 token；可用 --prefix-tokens 覆盖
TOKENS_PER_WORD = 1.63       # 词 → token 经验系数：实测 421/chat 三点拟合（353 词→555 token、
                             # 326 词→525、312 词→498），斜率约 1.11 token/词、固定开销约 163 token，
                             # 反推 513 token 需约 315 词。token 分块非严格线性，实测浮动 ±4%。
TIMEOUT = 300
MAX_ATTEMPTS = 4
RETRY_CODES = (404, 429, 500, 502, 503, 504)

# Messages 协议的请求形态开关（默认值与历史行为一致，仅供个别渠道适配）
#   319 实测：发 "thinking":{"type":"disabled"} 直接 400 thinking_disable_not_supported，
#   必须整段不发才能测；这不是缓存缺陷，是渠道不支持关思考。
THINKING_DISABLE = True      # False = 不发 thinking 字段（--no-thinking-disable）
#   319 实测：messages 路由把 system 整段丢弃（2k token 文本放进 system，
#   input_tokens 仍只有 96，模型答「0」=没看到），缓存前缀放 system 等于没发。
#   True = 把前缀改装进 messages[0].content 的 text 块并挂 cache_control（--prefix-in-user）。
PREFIX_IN_USER = False

USER_TEXT = "请用一句话概括你的角色。"

# ---------------------------------------------------------------- 动态随机前缀
# 随机正文词池（英文常用词，纯 ASCII，token 估算稳定）
_WORDS = (
    "harbor tide lantern current bearing chart compass horizon reef anchor voyage "
    "wind sail rope knot star latitude longitude meridian sextant clock error drift "
    "depth fathom reef shoal coast headland river ridge landmark memory wisdom ocean "
    "wave color temperature bird flight uncertainty companion observation knowledge "
    "accumulation practice origin instrument century essential mariner legible shore "
    "generation coasting safe slow rock conceal leap seafaring sight fixed home "
    "reference touch sky guide sun arc height noon observer north south wander "
    "night wheel pole still heaven revolve angle estimate accuracy measurement "
    "anchor countless featureless water harder cruel problem depend maddening east "
    "west travel compare local watch known place clock hold storm damp constant "
    "heave deck puzzle exist loss fleet aground fortune sink dimension position guess "
    "absence timekeeping lean method dead reckoning record heading speed stern count "
    "multiply distance calculation ingenious fragile small compound true apart notice "
    "silently track magnetic sliver magnetized iron turn settle point smother cloud "
    "subtlety geographic needle off amount iron tug astray careful correct table test "
    "discipline attention craft demand chart sheet shape coastline sound decade claim "
    "cartographer wrestle impossible draw round flat paper compromise distance famous "
    "projection stretch virtue straight line rule port steer simply patience quiet "
    "season windward leeward cable sounding lead line log glass sand minute degree "
    "azimuth declination variation deviation traverse survey triangulation baseline"
).split()

_TMEMES = ("Reading edition", "Bench note", "Ref sample", "Doc digest",
           "Text block", "Memo body", "Sheet extract", "File section")


def make_prefix(nonce, seed=None, target_tokens=None):
    """生成动态随机前缀，长度按目标 token 数反推词数。

    随机化的目的：避免与历史测试/其他渠道已写入的缓存前缀碰撞，
    保证「冷启动」是真的冷启动，测试结果不受既有缓存影响。

    长度：--prefix-tokens（默认 513）按 TOKENS_PER_WORD≈1.14 折算成词数，
    再叠加 nonce 与主题词的开销。注意多数上游要求 ≥1024 token 才建立缓存，
    513 token 是**门槛之下**的短输入对照，冷写可能全部为 0。
    """
    rnd = random.Random(seed if seed is not None else nonce)
    tokens = PREFIX_TOKENS if target_tokens is None else target_tokens
    # nonce + 主题词 + 标点约占 20~30 token，先扣掉再折算正文词数
    n_words = max(20, int((tokens - 30) / TOKENS_PER_WORD))
    body = " ".join(rnd.choice(_WORDS) for _ in range(n_words))
    # 随机切分成段落，进一步降低与任何既有前缀相同的可能
    step_max = max(120, n_words // 3)
    paras, i = [], 0
    while i < len(body):
        step = rnd.randint(max(60, step_max // 2), step_max)
        paras.append(body[i:i + step].strip())
        i += step
    return "%s %s.\n\n%s" % (rnd.choice(_TMEMES), nonce, "\n\n".join(paras))


def prefix_sha(text):
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]


# ---------------------------------------------------------------- 功能二：参数放行（mode 枚举）
# prompt_cache_options 是 OpenAI（GPT-5.6+ explicit cache breakpoints）的请求级字段，
# Anthropic Messages 协议规范里没有这个字段，该协议表达缓存只用 cache_control。
# 网关对「非本协议字段」一律静默忽略是跨协议网关的正确行为（LiteLLM 文档：
# "For other providers, it will be ignored."），因此 messages 上不判定 400。
# 依据：https://docs.litellm.ai/docs/completion/prompt_caching
#
# 参数放行测试共 7 项 / 渠道：
#   messages.implicit            正常请求放行     -> 200
#   responses.implicit           正常请求放行     -> 200
#   responses.readonly           非法枚举         -> 400
#   responses.bogus_mode         非法枚举对照组   -> 400
#   chat.implicit                正常请求放行     -> 200
#   chat.readonly                非法枚举         -> 400
#   chat.bogus_mode              非法枚举对照组   -> 400
MODE_CASES = [
    # mode,       期望状态码, 说明
    ("implicit", 200, "合法枚举，应放行"),
    ("readonly", 400, "非法枚举（缺陷单截图现场）"),
    ("bogus_mode", 400, "非法枚举对照组"),
]

# 按协议覆写期望：messages 协议只保留「正常请求是否 200 放行」这一条，
# 其余 mode 取值（readonly / bogus_mode）在该协议下直接不生成用例。
# 原因：prompt_cache_options 非本协议字段，测它不是准入项。
MODE_PROTO_OVERRIDE = {
    ("messages", "implicit"): (200, "正常 messages 请求应 200 放行（缓存开关生效）"),
}

# 该协议下只跑的 mode 列表（不含则不生成用例）
MODE_SKIP = {
    "messages": ("readonly", "bogus_mode"),
}


def mode_should_run(proto, mode):
    return mode not in MODE_SKIP.get(proto, ())


def mode_expect(proto, mode, expect, note):
    """返回该协议下该用例实际采用的期望状态码与说明。"""
    if (proto, mode) in MODE_PROTO_OVERRIDE:
        return MODE_PROTO_OVERRIDE[(proto, mode)]
    return expect, note


# 渠道未配置该协议路由时，网关在分发阶段就中止，与参数校验/缓存无关。
# 典型报文：{"error":{"code":"request_path","message":"No available channel for model X under group Y (distributor) ..."}}
UNSUPPORTED_MARKERS = (
    "No available channel for model",
    "no_available_channel",
)


def is_path_unsupported(raw):
    """判断响应是否为「渠道未配置该协议路由」（request_path 过滤不匹配）。"""
    body = raw or ""
    if '"request_path"' in body:
        return True
    return any(m in body for m in UNSUPPORTED_MARKERS)

# ---------------------------------------------------------------- 功能三：协议 × 流式 × 档位
PROTOS = ("messages", "responses", "chat")
PROTO_CN = {"messages": "Anthropic Messages (/v1/messages)",
            "responses": "OpenAI Responses (/v1/responses)",
            "chat": "OpenAI Chat (/v1/chat/completions)"}
ARMS = [
    # name,        stream, include_usage
    ("STREAM", True, True),
    ("NONSTREAM", False, None),
]
ARM_CN = {"STREAM": "流式 stream=true", "NONSTREAM": "非流式"}

# 档位: (ttl 值, 冷却等待秒数, 说明)
# 1h 档等 330s：5m 块实测寿命 301~302s（见 README §6），等 300s 正好卡在抖动区间，
# 会把「5m 桶还没过期」误读成「1h 建立」或反之。判定本身已改为只看档位证据（见
# judge_field 第 5 步），这里的等待只负责让 5m 桶确实过期，好验证 1h 桶是否存活。
TTL_CASES = [
    ("5m", 0, "写后立即读（验证 5 分钟内命中）"),
    ("1h", 330, "写后等待 330s（超过 5m 档实测有效期 301~302s）再读（验证 1h 桶存活）"),
]

# 功能四（变分支）三轮: (记录键, 请求 ttl, 说明)
UPGRADE_STEPS = [
    ("write_5m", "5m", "R1 写入：以 5m 档写前缀 P，建立 5m 缓存块"),
    ("write_1h", "1h", "R2 再写：紧接着对同一前缀 P 以 1h 档再写一次"),
    ("read_1h", "1h", "R3 复读：等待 --wait-1h 秒后仍以 1h 档读 P"),
]

HDR_5M = "Msh-Usage-Cache-Write-Tokens-5m"
HDR_1H = "Msh-Usage-Cache-Write-Tokens-1h"


# ---------------------------------------------------------------- 凭据与路由
def get_relay_key():
    if site_creds:
        try:
            k = site_creds.resolve("cn", "token")
            if k:
                return k
        except Exception:
            pass
    for name in ("NEWAPI_ADMIN_KEY", "PINDU_CN_TOKEN", "NEWAPI_KEY"):
        if os.environ.get(name):
            return os.environ[name]
    try:
        import winreg
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Environment") as reg:
            for name in ("NEWAPI_ADMIN_KEY", "PINDU_CN_TOKEN"):
                try:
                    v, _ = winreg.QueryValueEx(reg, name)
                    if v:
                        return v
                except FileNotFoundError:
                    pass
    except Exception:
        pass
    raise RuntimeError("未找到 relay Key（NEWAPI_ADMIN_KEY / PINDU_CN_TOKEN）")


def pinned_key(raw, channel):
    """NewAPI 多渠道占位：sk-xxx-<渠道号> 强制路由到指定渠道。"""
    base = (raw or "").strip()
    parts = base.split("-")
    if len(parts) >= 3 and parts[-1].isdigit():
        base = "-".join(parts[:-1])
    return "%s-%s" % (base, channel)


# ---------------------------------------------------------------- 请求构造
def max_out_for(proto, stream):
    """输出上限取档：三协议、流式与非流式统一用 MAX_OUT（默认 64）。

    历史特例：Messages 流式曾固定用 32，因为 Anthropic 把 usage 拆成
    message_start + message_delta 两个事件、缓存写入量只挂在 message_delta 上。
    2026-11-17 实测确认：max_tokens=1 时该事件不产生，messages 流式这一臂
    拿不到 cache_creation（usage_source 只有 sse.message_start）。默认 64 时
    该事件正常产生，无需再单独放宽；若把 --max-out 压到极小值做对照，仍可用
    --max-out-stream-messages 单独放宽这一臂。
    """
    if proto == "messages" and stream and MAX_OUT_STREAM_MESSAGES is not None:
        return MAX_OUT_STREAM_MESSAGES
    return MAX_OUT


def build(proto, sys_text, stream, include_usage, ttl=None, mode=None):
    h = {"Content-Type": "application/json"}
    max_out = max_out_for(proto, stream)
    if proto == "messages":
        url = "%s/v1/messages" % GATEWAY
        h["x-api-key"] = "__KEY__"
        h["anthropic-version"] = "2023-06-01"
        cc = {"type": "ephemeral"}
        if ttl:
            cc["ttl"] = ttl
        if PREFIX_IN_USER:
            # 前缀装进 user content 的 text 块并挂 cache_control。
            # 用于上游把 system 整段丢弃的渠道（实测 319）：此时 system 位缓存写不进去。
            payload = {
                "model": MODEL,
                "messages": [{"role": "user", "content": [
                    {"type": "text", "text": sys_text, "cache_control": cc},
                    {"type": "text", "text": USER_TEXT},
                ]}],
                "max_tokens": max_out,
                "stream": bool(stream),
            }
        else:
            payload = {
                "model": MODEL,
                "system": [{"type": "text", "text": sys_text, "cache_control": cc}],
                "messages": [{"role": "user", "content": USER_TEXT}],
                "max_tokens": max_out,
                "stream": bool(stream),
            }
        if THINKING_DISABLE:
            payload["thinking"] = {"type": "disabled"}
        # 档位双挂：顶层 cache_control 与内容块 cache_control 同值各挂一处。
        #
        # 依据 2026-12-25 渠道 529（jdcloud kimi-k3.1-pro）十组矩阵实测：
        #   · Kimi Messages **只认请求体顶层** 的 cache_control；内容块内的同名字段
        #     一律被静默忽略——挂 ttl=1h 也只写 5m 桶，且完全不挂 cc 时同样写 5m，
        #     证明块内字段零作用（不是"部分生效"）；未传顶层时按默认 5m 写入。
        #   · 交叉双挂实测：顶层1h+块内5m → 写 1h；顶层5m+块内1h → 写 5m，
        #     即块内既不能覆盖顶层也不会报 400。
        #   · Anthropic 原生 Claude 两种位置都认（块内=显式断点，顶层=自动作用到
        #     最后一个可缓存块），双挂合计 2 个断点，远低于 4 个上限。
        # 故双挂可一次覆盖两种语义，调用方无需判断模型厂商。
        # 反面教训：旧版只写块内，导致所有 Kimi 系渠道的 messages 1h 恒被判"降级"，
        # 实为探针写在了 Kimi 明确规定不生效的位置。
        payload["cache_control"] = dict(cc)
    elif proto == "responses":
        url = "%s/v1/responses" % GATEWAY
        h["Authorization"] = "Bearer __KEY__"
        payload = {
            "model": MODEL,
            "input": [{"role": "system", "content": sys_text},
                      {"role": "user", "content": USER_TEXT}],
            "max_output_tokens": max_out,
            "stream": bool(stream),
        }
    else:
        url = "%s/v1/chat/completions" % GATEWAY
        h["Authorization"] = "Bearer __KEY__"
        payload = {
            "model": MODEL,
            "messages": [{"role": "system", "content": sys_text},
                         {"role": "user", "content": USER_TEXT}],
            "max_completion_tokens": max_out,
            "reasoning_effort": "low",
            "stream": bool(stream),
        }
    if stream and proto == "chat" and include_usage is not None:
        payload["stream_options"] = {"include_usage": bool(include_usage)}
    # prompt_cache_options 是 OpenAI 侧的请求级字段（NewAPI 只在 openai_request.go
    # 里定义了这个键，claude.go 的 Claude DTO 里没有）。Anthropic Messages 表达
    # 缓存档位只用 cache_control.ttl，往 /v1/messages 塞 prompt_cache_options 会被
    # 网关解码阶段静默丢弃（既不生效也不报错）；更糟的是它会和上面挂好的
    # cache_control 形成两套 TTL 控制，让「1h 到底是谁开的」无法归因。
    # 故 messages 一律不发，只靠 cache_control。
    if (ttl is not None or mode is not None) and proto != "messages":
        opts = {}
        opts["mode"] = mode if mode is not None else "implicit"
        if ttl is not None:
            opts["ttl"] = ttl
        payload["prompt_cache_options"] = opts
    return url, h, payload


def send(url, headers, payload, key):
    headers = {k: v.replace("__KEY__", key) for k, v in headers.items()}
    body = json.dumps(payload).encode("utf-8")
    out = {"status_code": None, "headers": {}, "raw": "", "parsed": None,
           "error": None, "elapsed_ms": None, "ttft_ms": None, "attempts": 0}
    for i in range(MAX_ATTEMPTS):
        out["attempts"] = i + 1
        req = urllib.request.Request(url, headers=headers, data=body)
        t0 = time.time()
        try:
            with urllib.request.urlopen(req, timeout=TIMEOUT) as resp:
                out["status_code"] = resp.status
                out["headers"] = dict(resp.headers.items())
                first = None
                chunks = []
                for line in resp:
                    if first is None:
                        first = time.time()
                    chunks.append(line.decode("utf-8", errors="replace"))
                out["elapsed_ms"] = round((time.time() - t0) * 1000, 2)
                out["ttft_ms"] = round((first - t0) * 1000, 2) if first else None
                out["raw"] = "".join(chunks)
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
            if e.code in RETRY_CODES and i < MAX_ATTEMPTS - 1:
                time.sleep(min(1.5 * (i + 1), 6))
                continue
            return out
        except Exception as e:
            out["error"] = "%s: %s" % (type(e).__name__, e)
            out["elapsed_ms"] = round((time.time() - t0) * 1000, 2)
            if i < MAX_ATTEMPTS - 1:
                time.sleep(min(1.5 * (i + 1), 6))
                continue
            return out
    return out


# ---------------------------------------------------------------- 解析
def sse_events(raw):
    evs, cur = [], None
    for line in (raw or "").split("\n"):
        s = line.strip()
        if not s:
            continue
        if s.startswith("event:"):
            cur = s[6:].strip()
        elif s.startswith("data:"):
            d = s[5:].strip()
            if d and d != "[DONE]":
                evs.append((cur, d))
    return evs


def usage_of(proto, stream, res):
    """-> (usage, usage_source)"""
    if not stream:
        p = res.get("parsed") or {}
        if isinstance(p, dict) and isinstance(p.get("usage"), dict):
            return p["usage"], "body.usage"
        return {}, "none"
    evs = sse_events(res.get("raw"))
    if proto == "messages":
        # 每个事件自己给一组 (input, read, creation)。上游两个事件的口径并不总一致
        # （message_start 的 input_tokens 有时已是整段输入、有时 delta 又重复给出
        # 另一组数），因此**不能跨事件按字段相加**（会把 491 + 384 加成 875）。
        # 正确做法：对每个事件按 Anthropic 官方语义算出「该事件的总输入」
        # = input + cache_read + cache_creation，再在事件之间取最大值。
        cand = []
        merged, src = {}, None
        MAXFIELDS = ("input_tokens", "prompt_tokens", "cache_read_input_tokens",
                     "cache_creation_input_tokens")

        def merge(u):
            for k, v in u.items():
                if k in MAXFIELDS and isinstance(v, (int, float)) \
                        and not isinstance(v, bool):
                    old = merged.get(k)
                    merged[k] = v if not isinstance(old, (int, float)) else max(old, v)
                elif isinstance(v, dict) and isinstance(merged.get(k), dict):
                    merged[k].update(v)
                else:
                    merged[k] = v
            it = u.get("input_tokens") or 0
            if isinstance(it, (int, float)):
                cand.append(it + (u.get("cache_read_input_tokens") or 0)
                            + (u.get("cache_creation_input_tokens") or 0))

        for ev, data in evs:
            try:
                d = json.loads(data)
            except Exception:
                continue
            if ev == "message_start" and isinstance(d.get("message"), dict):
                u = d["message"].get("usage") or {}
                if u:
                    merge(u)
                    src = "sse.message_start"
            elif ev == "message_delta" and isinstance(d.get("usage"), dict):
                merge(d["usage"])
                src = (src + "+message_delta") if src else "sse.message_delta"
        if cand:
            # 供 cache_view() 取用：这是「各事件自报总输入」的最大值，避免跨事件相加
            merged["_prompt_total_max"] = max(cand)
        return merged, (src or "none")
    if proto == "responses":
        for ev, data in reversed(evs):
            try:
                d = json.loads(data)
            except Exception:
                continue
            r = d.get("response") if isinstance(d.get("response"), dict) else None
            if r and isinstance(r.get("usage"), dict) and r["usage"]:
                return r["usage"], "sse.%s.response.usage" % (ev or "chunk")
            if isinstance(d.get("usage"), dict) and d["usage"]:
                return d["usage"], "sse.%s.usage" % (ev or "chunk")
        return {}, "none"
    for ev, data in reversed(evs):
        try:
            d = json.loads(data)
        except Exception:
            continue
        if isinstance(d.get("usage"), dict) and d["usage"]:
            return d["usage"], "sse.%s.usage" % (ev or "chunk")
    return {}, "none"


def walk_tier_keys(obj, path=""):
    """递归找出 key 含 5m / 1h 的字段路径（usage 里的档位区分字段）。"""
    hits = {}
    if isinstance(obj, dict):
        for k, v in obj.items():
            p = "%s.%s" % (path, k) if path else k
            kl = k.lower().replace("_", "")
            if ("5m" in kl or "1h" in kl) and not isinstance(v, (dict, list)):
                hits[p] = v
            if isinstance(v, (dict, list)):
                hits.update(walk_tier_keys(v, p))
    elif isinstance(obj, list):
        for i, v in enumerate(obj):
            hits.update(walk_tier_keys(v, "%s[%d]" % (path, i)))
    return hits


def cache_view(proto, usage):
    """统一成 write / read / prompt / output 四个量。"""
    v = {"write": 0, "read": 0, "prompt": 0, "output": 0, "hit_rate": None}
    if not usage:
        return v
    det = usage.get("input_tokens_details") or usage.get("prompt_tokens_details") or {}
    if proto == "messages":
        # Anthropic 语义：input_tokens 只统计「未走缓存」的那部分输入，总输入 =
        # input_tokens + cache_read_input_tokens + cache_creation_input_tokens。
        # 早期版本漏加 cache_creation，导致「总输入 196 / 写入 1536」这类假矛盾
        # （写入量看起来超过总输入，实则总输入 1732），会误导计数一致性判定。
        # 流式另有坑：两个 SSE 事件各报一组数，跨事件按字段相加会重复计数
        # （491 + 384 → 875），故优先用 usage_of() 预先算好的单事件最大值。
        v["read"] = usage.get("cache_read_input_tokens", 0) or 0
        v["write"] = usage.get("cache_creation_input_tokens", 0) or 0
        v["prompt"] = usage.get("_prompt_total_max") or (
            (usage.get("input_tokens", 0) or 0) + v["read"] + v["write"])
        v["output"] = usage.get("output_tokens", 0) or 0
    else:
        v["prompt"] = usage.get("input_tokens", usage.get("prompt_tokens", 0)) or 0
        v["output"] = usage.get("output_tokens", usage.get("completion_tokens", 0)) or 0
        v["read"] = det.get("cached_tokens", 0) or 0
        w = det.get("cache_write_tokens", 0) or 0
        w = w or (usage.get("cache_write_tokens", 0) or 0)
        w = w or (det.get("cache_creation_input_tokens", 0) or 0)
        w = w or (usage.get("cache_creation_input_tokens", 0) or 0)
        v["write"] = w
    if v["prompt"]:
        v["hit_rate"] = round(v["read"] / v["prompt"] * 100, 2)
    return v


def pick_hdr(headers, name):
    for k, v in (headers or {}).items():
        if k.lower() == name.lower():
            return v
    return None


def header_view(headers):
    return {
        "all": dict(headers or {}),
        "v5m": pick_hdr(headers, HDR_5M),
        "v1h": pick_hdr(headers, HDR_1H),
        "has_5m": pick_hdr(headers, HDR_5M) is not None,
        "has_1h": pick_hdr(headers, HDR_1H) is not None,
    }


def round_record(state, res, proto, stream):
    usage, src = usage_of(proto, stream, res)
    hv = header_view(res["headers"])
    cv = cache_view(proto, usage)
    # _prompt_total_max 是 usage_of 内部派生的「各事件自报总输入最大值」，
    # 只用于 cache_view 计算，不写进 JSON，避免污染原始 usage 报文。
    usage.pop("_prompt_total_max", None)
    return {
        "state": state,
        "status_code": res["status_code"],
        "error": res["error"],
        "elapsed_ms": res["elapsed_ms"],
        "ttft_ms": res["ttft_ms"],
        "headers": hv["all"],
        "header_5m": hv["v5m"],
        "header_1h": hv["v1h"],
        "header_has_5m": hv["has_5m"],
        "header_has_1h": hv["has_1h"],
        "usage_source": src,
        "usage": usage,
        "usage_tier": walk_tier_keys(usage),
        "cache": cv,
        "raw": (res["raw"] or "")[:16000],
        "raw_length": len(res["raw"] or ""),
    }


# ---------------------------------------------------------------- 任务
def task_mode(channel, key, proto, mode, expect, note):
    expect, note = mode_expect(proto, mode, expect, note)
    nonce = "%s-MODE-%s-%s-%d" % (channel, proto, mode, random.randint(10 ** 8, 10 ** 9))
    sys_text = make_prefix(nonce, seed=nonce)
    url, h, payload = build(proto, sys_text, False, None, ttl="5m", mode=mode)
    res = send(url, h, payload, key)
    got = res["status_code"]
    body = (res["raw"] or "")[:1500]
    unsupported = is_path_unsupported(body)
    if unsupported:
        # 渠道没有配该协议的路由，请求在分发阶段就被拒，测不到参数校验
        passed, verdict = None, "跳过：渠道未配置该协议路由（HTTP %s）" % got
    elif expect is None:
        passed, verdict = None, "不判定：%s，实测 %s" % (note, got)
    else:
        passed = (got == expect)
        verdict = "通过" if passed else "不通过（期望 %s，实测 %s）" % (expect, got)
    return {
        "kind": "mode", "channel": channel, "protocol": proto, "mode": mode,
        "expect": expect, "actual": got, "pass": passed, "verdict": verdict,
        "unsupported": unsupported,
        "note": note, "error_body": body, "request_body": payload,
        "elapsed_ms": res["elapsed_ms"], "error": res["error"],
    }


def make_field_ctx(channel, key, proto, arm, stream, include_usage, ttl, wait_s):
    """构造一个「冷写 → (等待) → 热读 → 热读热写」场景的完整上下文（请求体与前缀一次生成、三轮复用）。"""
    nonce = "%s-%s-%s-%s-%d" % (channel, proto, arm, ttl, random.randint(10 ** 8, 10 ** 9))
    sys_text = make_prefix(nonce, seed=nonce)
    url, h, payload = build(proto, sys_text, stream, include_usage, ttl=ttl)
    return {
        "kind": "field", "channel": channel, "protocol": proto, "arm": arm,
        "ttl": ttl, "wait_cfg": wait_s, "stream": bool(stream), "nonce": nonce,
        "prefix_sha": prefix_sha(sys_text), "prefix_len": len(sys_text),
        "prefix_tokens_cfg": PREFIX_TOKENS, "prefix_words": len(sys_text.split()),
        "prefix_head": sys_text[:160], "request_body": payload,
        "_url": url, "_headers": h, "_payload": payload, "_key": key,
    }


def do_cold(ctx):
    res = send(ctx["_url"], ctx["_headers"], ctx["_payload"], ctx["_key"])
    ctx["_cold_done"] = time.time()
    ctx["cold"] = round_record("cold", res, ctx["protocol"], ctx["stream"])
    return ctx


def do_warm(ctx):
    t0 = time.time()
    res = send(ctx["_url"], ctx["_headers"], ctx["_payload"], ctx["_key"])
    ctx["wait_seconds"] = round(t0 - ctx["_cold_done"], 1)
    ctx["warm"] = round_record("warm", res, ctx["protocol"], ctx["stream"])
    ctx["_warm_done"] = time.time()
    return ctx


def do_warm2(ctx):
    """热读热写：热读之后紧接着再发一次完全相同的请求。

    关注两点：
      1. 连续命中 —— 第三次的 read 是否仍 > 0（缓存是否稳定可重复读）；
      2. 不重复计费 —— 第三次的 write 是否为 0（同一前缀被反复按写入计费属缺陷）。
    """
    t0 = time.time()
    res = send(ctx["_url"], ctx["_headers"], ctx["_payload"], ctx["_key"])
    ctx["warm2_gap_seconds"] = round(t0 - (ctx.get("_warm_done") or t0), 1)
    ctx["warm2"] = round_record("warm2", res, ctx["protocol"], ctx["stream"])
    return ctx


# ---------------------------------------------------------------- 功能四：5m 写入 → 同前缀 1h 再写
def make_upgrade_ctx(channel, key, proto, arm, stream, include_usage, wait_s):
    """功能四场景上下文：一条随机前缀 + 两个档位的请求体（5m 写 / 1h 再写与复读）。

    前缀只生成一次、两个档位共用 —— 否则「1h 再写」就成了另一段前缀的冷写，
    测不到「已有 5m 块时再挂 1h 档」这个真正要回答的问题。
    """
    nonce = "%s-%s-%s-UP1H-%d" % (channel, proto, arm, random.randint(10 ** 8, 10 ** 9))
    sys_text = make_prefix(nonce, seed=nonce)
    u5, h5, p5 = build(proto, sys_text, stream, include_usage, ttl="5m")
    _u1, _h1, p1 = build(proto, sys_text, stream, include_usage, ttl="1h")
    return {
        "kind": "upgrade", "channel": channel, "protocol": proto, "arm": arm,
        "wait_cfg": wait_s, "stream": bool(stream), "nonce": nonce,
        "prefix_sha": prefix_sha(sys_text), "prefix_len": len(sys_text),
        "prefix_tokens_cfg": PREFIX_TOKENS, "prefix_words": len(sys_text.split()),
        "prefix_head": sys_text[:160],
        "request_body_5m": p5, "request_body_1h": p1,
        "steps": [{"step": s, "ttl": t, "note": n} for s, t, n in UPGRADE_STEPS],
        "_url": u5, "_headers": h5, "_key": key, "_p5": p5, "_p1": p1,
    }


def do_upgrade_write_5m(ctx):
    """R1：以 5m 档写入前缀 P。"""
    res = send(ctx["_url"], ctx["_headers"], ctx["_p5"], ctx["_key"])
    ctx["_r1_done"] = time.time()
    ctx["write_5m"] = round_record("write_5m", res, ctx["protocol"], ctx["stream"])
    return ctx


def do_upgrade_write_1h(ctx):
    """R2：同一前缀、紧接着改用 1h 档再写一次。"""
    t0 = time.time()
    res = send(ctx["_url"], ctx["_headers"], ctx["_p1"], ctx["_key"])
    ctx["rewrite_gap_seconds"] = round(t0 - (ctx.get("_r1_done") or t0), 1)
    ctx["_r2_done"] = time.time()
    ctx["write_1h"] = round_record("write_1h", res, ctx["protocol"], ctx["stream"])
    return ctx


def do_upgrade_read_1h(ctx):
    """R3：等过 5m 块有效期后，仍以 1h 档读同一前缀。"""
    t0 = time.time()
    res = send(ctx["_url"], ctx["_headers"], ctx["_p1"], ctx["_key"])
    ctx["wait_seconds"] = round(t0 - (ctx.get("_r1_done") or t0), 1)
    ctx["read_1h"] = round_record("read_1h", res, ctx["protocol"], ctx["stream"])
    return ctx


def tier_evidence(rec, tier="1h"):
    """取某一轮记录里的档位写入量证据：响应头优先，回落 usage 档位字段。

    返回 {"tier","header","body","evidence","paths"}。「1h 档是否真的建立」
    必须看 evidence，**不能**看「等待后仍命中」—— 5m 桶实测常常活过 300s。
    """
    want = "1h" if tier == "1h" else "5m"
    try:
        hv = int(float(rec.get("header_1h" if want == "1h" else "header_5m") or 0))
    except Exception:
        hv = 0
    body, paths = 0, []
    for p, v in (rec.get("usage_tier") or {}).items():
        if want in p.lower().replace("_", "") and isinstance(v, (int, float)) \
                and not isinstance(v, bool):
            paths.append(p)
            body = max(body, int(v))
    return {"tier": want, "header": hv, "body": body,
            "evidence": max(hv, body), "paths": paths}


# ---------------------------------------------------------------- 判定
def judge_field(r):
    """功能三判定。

    判定顺序（先排除「测不出来」，再判缓存是否生效）：
      1. 冷写非 200          -> blocked（渠道/请求问题，不是缓存结论）
      2. 热读非 200 或异常    -> error  （网络或服务端抖动，不能当成「缓存未生效」）
      3. 两轮都没有 usage     -> bad    （协议层就没回传）
      4. 冷写/热读量判缓存    -> ok / bad
      5. 1h 档读不到          -> bad    （时效性未生效，属准入硬项）
      6. 热读量 != 冷写量     -> 降级   （部分命中，不能算完整生效）
      7. 第三轮热读热写       -> 连续命中且不重复计费才算稳；命中却再计写入、或
                                 直接读不到，都降级并记录证据
    """
    c, w = r["cold"], r["warm"]
    w2 = r.get("warm2") or {}
    cv, wv = c.get("cache") or {}, w.get("cache") or {}
    w2v = w2.get("cache") or {}
    hdr_any = (c["header_has_5m"] or c["header_has_1h"]
               or w["header_has_5m"] or w["header_has_1h"])
    tier_keys = list(c["usage_tier"]) + [x for x in w["usage_tier"] if x not in c["usage_tier"]]
    usage_ok = c["usage_source"] != "none" or w["usage_source"] != "none"
    ttl = r.get("ttl")
    write_v, read_v = cv.get("write") or 0, wv.get("read") or 0
    base_out = dict(hdr_any=hdr_any, tier_keys=tier_keys, ttl=ttl,
                    write=write_v, read=read_v, wait_seconds=r.get("wait_seconds"),
                    w2_present=bool(w2), w2_read=w2v.get("read") or 0,
                    w2_write=w2v.get("write") or 0,
                    w2_gap=r.get("warm2_gap_seconds"))

    # 1. 冷写请求本身失败
    if c["status_code"] != 200:
        if is_path_unsupported(c.get("raw")):
            return dict(level="unsupported",
                        verdict="渠道未配置该协议路由，本次测不到缓存（HTTP %s）" % c["status_code"],
                        **base_out)
        return dict(level="blocked",
                    verdict="冷写请求失败（HTTP %s），缓存结论不成立" % c["status_code"], **base_out)

    # 2. 热读请求失败 —— 必须和「缓存未生效」区分开
    if w.get("status_code") != 200:
        why = w.get("error") or ("HTTP %s" % w.get("status_code"))
        return dict(level="error",
                    verdict="热读请求失败（%s），非缓存问题，需复测" % why, **base_out)

    # 3. 两轮都拿不到 usage
    if not usage_ok:
        return dict(level="bad", verdict="响应中无 usage", usage_ok=False, **base_out)

    # 4. 缓存写入/命中基本判定
    if write_v > 0 and read_v > 0:
        base, level = "冷写 %s → 热读 %s" % (write_v, read_v), "ok"
    elif write_v == 0 and read_v > 0:
        base, level = "冷写 0（未上报）→ 热读 %s" % read_v, "bad"
    elif write_v > 0 and read_v == 0:
        base, level = "冷写 %s → 热读 0（未命中）" % write_v, "bad"
    else:
        base, level = "冷写 0 / 热读 0（缓存未生效）", "warn"
        if PREFIX_TOKENS < 900:
            # 默认 513 是刻意构造的短输入对照；部分上游（京东云）最小缓存块 512，
            # 513 目标折算后总输入会落到 425~521，冷写为 0 属门槛问题而非功能缺陷
            base += "（前缀 %d token 偏短，若上游有最小缓存块门槛请用 --prefix-tokens 900 复测）" \
                    % PREFIX_TOKENS

    # 5. 1h 档时效性 —— 只看档位证据，不看「等待后是否仍命中」
    #    依据同 tier_evidence 与 README：5m 桶实测常活过 300s，单凭「仍命中」
    #    会把 5m 桶当成 1h 桶（历史误判）。判定分四种：
    #      有 1h 档位证据              -> 1h 建立；命中与否只用来判 1h 桶存活
    #      无证据但上游回传了档位字段   -> bad（命中也不能证明是 1h，属静默降级）
    #      上游压根不回传任何档位字段   -> unproven（无法取证，不下结论）
    te_c1h = te_w1h = None
    if ttl == "1h":
        waited = r.get("wait_seconds")
        wait_txt = ("%ss" % waited) if waited else "5m+"
        te_c1h, te_w1h = tier_evidence(c, "1h"), tier_evidence(w, "1h")
        ev = max(te_c1h["evidence"], te_w1h["evidence"])
        ev_from = "冷写" if te_c1h["evidence"] >= te_w1h["evidence"] else "热读"
        if ev > 0:
            base += "；1h 档已建立（%s ephemeral_1h_input_tokens=%s）" % (ev_from, ev)
            if read_v > 0:
                base += "，等待 %s 后仍命中 %s（1h 桶存活）" % (wait_txt, read_v)
            else:
                level = "bad"
                base += "，但等待 %s 后未命中（1h 桶未存活）" % wait_txt
        elif not (hdr_any or tier_keys):
            level = "unproven"
            base += ("；上游未回传任何档位字段（无 5m/1h 响应头，usage 也没有档位"
                     "字段），1h 是否建立无法取证")
        elif read_v > 0:
            level = "bad"
            base += ("；无 1h 档位证据（等待 %s 后仍命中 %s，但 5m 桶实测常活过 "
                     "300s，命中不能证明 1h）" % (wait_txt, read_v))
        else:
            level = "bad"
            base += "；无 1h 档位证据且等待 %s 后未命中，1h 档未生效" % wait_txt

    # 6. 热读量必须等量命中；只读到一部分 = 部分命中，不能算完整生效
    if write_v > 0 and 0 < read_v < write_v:
        base += "；热读量少于写入量（%s < %s），部分命中" % (read_v, write_v)
        if level == "ok":
            level = "warn"

    # 7. 第三轮（热读热写）：连续命中 + 不重复计费
    if w2:
        if w2.get("status_code") != 200:
            base += "；第三轮请求失败（HTTP %s）" % w2.get("status_code")
            if level == "ok":
                level = "warn"
        else:
            r2, w2w = w2v.get("read") or 0, w2v.get("write") or 0
            if r2 > 0 and w2w == 0:
                base += "；第三轮连续命中 %s 且无重复写入" % r2
            elif r2 > 0 and w2w > 0:
                base += "；第三轮命中 %s 但同时重复写入 %s（重复计费）" % (r2, w2w)
                if level in ("ok", "warn"):
                    level = "warn"
            elif r2 == 0 and w2w > 0:
                base += "；第三轮未命中且重复写入 %s（命中不稳定）" % w2w
                if level in ("ok",):
                    level = "warn"
            else:
                base += "；第三轮未命中（读 0 / 写 0，命中不稳定）"
                if level in ("ok",):
                    level = "warn"

    extras = []
    if not hdr_any:
        extras.append("无 5m/1h 响应头")
    if not tier_keys:
        extras.append("usage 无 5m/1h 档位字段")
    if extras:
        suffix = "；" + "；".join(extras)
    elif te_c1h is not None and max(te_c1h["evidence"], (te_w1h or {}).get("evidence", 0)) == 0:
        # 字段都在，但 1h 档没写进去 —— 这就是降级的实证，别在措辞上说「齐全」
        suffix = "；档位字段存在，但无任何 1h 写入量"
    else:
        suffix = "；头与 usage 档位字段齐全"
    verdict = base + suffix
    if extras and level == "ok":
        level = "warn"
    return dict(level=level, verdict=verdict, hdr_any=hdr_any, tier_keys=tier_keys,
                usage_ok=usage_ok, ttl=ttl, write=write_v, read=read_v,
                wait_seconds=r.get("wait_seconds"),
                tier_1h=dict(cold=te_c1h, warm=te_w1h) if te_c1h else None,
                w2_present=bool(w2), w2_read=w2v.get("read") or 0,
                w2_write=w2v.get("write") or 0, w2_gap=r.get("warm2_gap_seconds"))


# ---------------------------------------------------------------- 功能四判定
def judge_upgrade(r):
    """功能四判定：5m 写入 → 同前缀 1h 再写 → 等过 5m 有效期后 1h 复读。

    判定顺序（先排除「测不出来」，再判 1h 档是否建立与存活）：
      1. R1（5m 写）非 200            -> blocked / unsupported
      2. R2（1h 再写）非 200         -> error（非缓存结论，需复测）
      3. R3（1h 复读）非 200         -> 记瑕疵，不推翻 1h 建立的证据
      4. R1 写入量为 0               -> warn（多半是前缀未够最小缓存块门槛）
      5. R2 头与 body 都无 1h 证据   -> bad（1h 被静默降级成 5m）
      6. R3 等待后读不到             -> bad（1h 桶建立但没存活）
      7. 重复计费 / 头缺失 / 部分命中 -> warn
    """
    w5 = r.get("write_5m") or {}
    w1 = r.get("write_1h") or {}
    r3 = r.get("read_1h") or {}
    c5, c1, c3 = (w5.get("cache") or {}), (w1.get("cache") or {}), (r3.get("cache") or {})
    e5, e1 = tier_evidence(w5, "5m"), tier_evidence(w1, "1h")
    w5_write, w1_write, w1_read = c5.get("write") or 0, c1.get("write") or 0, c1.get("read") or 0
    r3_read, r3_write = c3.get("read") or 0, c3.get("write") or 0
    waited = r.get("wait_seconds")
    base_out = dict(
        w5_write=w5_write, w5_read=c5.get("read") or 0,
        w1_write=w1_write, w1_read=w1_read,
        h1_header=e1["header"], h1_body=e1["body"], h1_evidence=e1["evidence"],
        h1_paths=e1["paths"], h5_evidence=e5["evidence"],
        r3_read=r3_read, r3_write=r3_write, r3_wait=waited,
        rewrite_gap=r.get("rewrite_gap_seconds"))

    # 1. R1 失败
    if w5.get("status_code") != 200:
        if is_path_unsupported(w5.get("raw")):
            return dict(level="unsupported",
                        verdict="渠道未配置该协议路由，本次测不到缓存（HTTP %s）"
                                % w5.get("status_code"), **base_out)
        return dict(level="blocked",
                    verdict="R1 5m 写入失败（HTTP %s），缓存结论不成立"
                            % w5.get("status_code"), **base_out)

    # 2. R2 失败
    if w1.get("status_code") != 200:
        return dict(level="error",
                    verdict="R2 1h 再写请求失败（%s），非缓存问题，需复测"
                            % (w1.get("error") or ("HTTP %s" % w1.get("status_code"))),
                    **base_out)

    # 4. 5m 冷写本身就是 0 —— 先怀疑前缀门槛，不急着判 1h
    if w5_write == 0:
        return dict(level="warn",
                    verdict="R1 5m 写入量为 0（前缀 %d token 可能未够最小缓存块门槛），"
                            "1h 再写的结论不可靠；建议加大 --prefix-tokens 复测"
                            % r.get("prefix_tokens_cfg", 0), **base_out)

    parts = ["5m 写入 %s" % w5_write]
    level = "ok"

    # 5. 1h 档是否真的建立（只能看头/body，不能看「仍命中」）
    if e1["evidence"] > 0:
        parts.append("紧接 %ss 后 1h 再写：1h 档已建立（头 %s / body %s），"
                     "该次读 %s、写 %s"
                     % (r.get("rewrite_gap_seconds"), e1["header"], e1["body"],
                        w1_read, w1_write))
        if e1["header"] == 0 and e1["body"] > 0:
            parts.append("响应头无 1h 字段，仅 body 有档位字段")
            level = "warn"
    elif e5["evidence"] > 0:
        # 上游确实区分档位（5m 有证据），1h 却没有 -> 真降级
        parts.append("紧接 %ss 后 1h 再写：5m 档有证据（%s）而 1h 全无，1h 档被降级为 5m"
                     % (r.get("rewrite_gap_seconds"), e5["evidence"]))
        level = "bad"
    else:
        # 头与 usage 都没有任何档位字段：上游根本不区分档位，判不出降级，只能记「无法取证」
        parts.append("紧接 %ss 后 1h 再写：响应头与 usage 均无任何档位字段，"
                     "上游不区分 5m/1h，1h 档无法取证（不判降级）"
                     % r.get("rewrite_gap_seconds"))
        level = "unproven"

    # 6. 1h 桶是否存活（等过 5m 有效期）
    if r3.get("status_code") != 200:
        parts.append("R3 复读请求失败（HTTP %s）" % r3.get("status_code"))
        if level == "ok":
            level = "warn"
    elif r3_read > 0:
        if e1["evidence"] > 0:
            parts.append("等待 %ss 后以 1h 复读仍命中 %s，1h 桶存活" % (waited, r3_read))
        else:
            # 这一步是关键陷阱：1h 根本没建立，命中只能来自 5m 桶（实测常活过 300s）
            parts.append("等待 %ss 后仍命中 %s，但无任何 1h 证据，命中的是 5m 桶残留"
                         "（上游未区分档位或 1h 未透传），不能据此判 1h 生效"
                         % (waited, r3_read))
        if r3_write > 0:
            parts.append("复读同时重复写入 %s（重复计费）" % r3_write)
    else:
        if e1["evidence"] > 0:
            parts.append("等待 %ss 后以 1h 复读未命中（读 0 / 写 %s），1h 桶未存活"
                         % (waited, r3_write))
            level = "bad"
        else:
            parts.append("等待 %ss 后复读未命中（读 0 / 写 %s）；上游无档位字段，"
                         "无法区分「1h 未建立」与「5m 已到期」" % (waited, r3_write))

    # 7. 重复计费 / 部分命中
    if w1_read == 0 and w1_write > 0 and e1["evidence"] > 0:
        parts.append("1h 再写未读到既有 5m 块，又按写入计费一遍（重复计费）")
        if level == "ok":
            level = "warn"
    if w1_read > 0 and w1_write > 0:
        parts.append("1h 再写命中 %s 的同时又写入 %s（重复计费）" % (w1_read, w1_write))
        if level == "ok":
            level = "warn"
    elif w1_read == 0 and e1["evidence"] > 0 and level == "ok":
        parts.append("1h 再写未命中既有 5m 块（前缀未被复用）")
        level = "warn"
    if r3_write > 0 and r3_read == 0 and level != "bad":
        level = "warn"

    parts = [p for p in parts if p]
    return dict(level=level, verdict="；".join(parts), **base_out)


# ---------------------------------------------------------------- 离线自检
def self_test():
    """离线自检：不联网，只校验前缀长度、输出上限与三轮判定逻辑。"""
    global PREFIX_TOKENS, MAX_OUT, MAX_OUT_STREAM_MESSAGES
    ok = True

    def chk(name, cond, detail=""):
        nonlocal ok
        print("  [%s] %s %s" % ("PASS" if cond else "FAIL", name, detail))
        if not cond:
            ok = False

    print("自检 1：前缀长度（目标 %d token）" % PREFIX_TOKENS)
    est = []
    for i in range(5):
        t = make_prefix("SELFTEST-%d" % i)
        words = len(t.split())
        # 词数 × 经验系数 + nonce/主题词开销，作为 token 估算
        tok = int(words * TOKENS_PER_WORD)
        est.append(tok)
        chk("样本 %d 词数=%d 估算 token=%d（目标 %d ±20%%）"
            % (i, words, tok, PREFIX_TOKENS),
            abs(tok - PREFIX_TOKENS) <= PREFIX_TOKENS * 0.2)
    chk("前缀互不相同（随机化有效）",
        len({make_prefix("SELFTEST-%d" % i) for i in range(5)}) == 5)

    print("自检 2：输出上限（三协议 × 流式/非流式）")
    for proto in PROTOS:
        for arm, stream, _ in ARMS:
            v = max_out_for(proto, stream)
            want = MAX_OUT_STREAM_MESSAGES if (proto == "messages" and stream
                                               and MAX_OUT_STREAM_MESSAGES is not None) else MAX_OUT
            chk("%s/%s max_out=%s" % (proto, arm, v), v == want, "期望 %s" % want)
    chk("默认输出为 64", max_out_for("chat", True) == 64 and max_out_for("messages", True) == 64)

    print("自检 3：请求体对三协议都带输出上限与缓存前缀")
    for proto in PROTOS:
        url, h, p = build(proto, "PREFIX", False, None, ttl="5m")
        key = {"messages": "max_tokens", "responses": "max_output_tokens",
               "chat": "max_completion_tokens"}[proto]
        chk("%s 请求体 %s=%s" % (proto, key, p.get(key)), p.get(key) == MAX_OUT)
        if proto == "messages":
            # messages 只能靠 cache_control 表达档位；prompt_cache_options 不是本协议字段，
            # 网关 Claude DTO 里没有这个键，发了会被静默丢弃（还会与 cache_control 双重控制）
            chk("messages 不携带 prompt_cache_options（非本协议字段）",
                "prompt_cache_options" not in p)
            ccs = [b.get("cache_control") for b in (p.get("system") or [])
                   if isinstance(b, dict)]
            for m in (p.get("messages") or []):
                if isinstance(m.get("content"), list):
                    ccs += [b.get("cache_control") for b in m["content"]
                            if isinstance(b, dict)]
            ccs = [c for c in ccs if c]
            chk("messages 用 cache_control.ttl=5m 表达档位",
                bool(ccs) and ccs[0].get("ttl") == "5m", str(ccs))
            chk("messages 顶层也挂 cache_control.ttl=5m（Kimi 只认顶层，块内被忽略）",
                (p.get("cache_control") or {}).get("type") == "ephemeral"
                and (p.get("cache_control") or {}).get("ttl") == "5m",
                str(p.get("cache_control")))
        else:
            chk("%s 请求体带 prompt_cache_options.ttl" % proto,
                (p.get("prompt_cache_options") or {}).get("ttl") == "5m")
        # messages 前缀在 system；responses 在 input[0]；chat 在 messages[0]（system role）
        if proto == "messages":
            slot = (p.get("system") or [{}])[0]
        elif proto == "responses":
            slot = (p.get("input") or [{}])[0]
        else:
            slot = (p.get("messages") or [{}])[0]
        chk("%s 前缀进 system 位" % proto, "PREFIX" in json.dumps(slot, ensure_ascii=False))

    print("自检 4：三轮判定（构造假记录，不联网）")
    def mk(write, read, w2read, w2write, ttl="5m", code=200, h1="0", tier1h=0,
           wait=0, no_tier=False):
        # 头与 usage 档位字段都给全，避免「字段缺失」把 ok 降级成 warn
        if no_tier:
            tier, h5, hv1, has5, has1 = {}, None, None, False, False
        else:
            tier = {"a.ephemeral_5m_input_tokens": 1}
            if tier1h:
                tier["cache_creation.ephemeral_1h_input_tokens"] = tier1h
            h5, hv1, has5, has1 = "513", h1, True, True
        rec = dict(state="x", status_code=code, error=None, elapsed_ms=1, ttft_ms=1,
                   headers={}, header_5m=h5, header_1h=hv1,
                   header_has_5m=has5, header_has_1h=has1,
                   usage_source="json", usage={}, usage_tier=tier,
                   cache={"write": write, "read": read, "prompt": 513, "output": 1,
                          "hit_rate": None})
        r = dict(cold=rec, warm=dict(rec, cache={"write": 0, "read": read, "prompt": 513,
                                                 "output": 1, "hit_rate": None}),
                 ttl=ttl, wait_seconds=wait, protocol="chat", arm="STREAM", channel="0")
        r["warm2"] = dict(rec, cache={"write": w2write, "read": w2read, "prompt": 513,
                                      "output": 1, "hit_rate": None})
        r["warm2_gap_seconds"] = 1.0
        return r

    j = judge_field(mk(513, 513, 513, 0))
    chk("正常三轮 → ok", j["level"] == "ok", j["verdict"])
    j = judge_field(mk(513, 513, 513, 513))
    chk("第三轮命中却重复写入 → warn", j["level"] == "warn", j["verdict"])
    j = judge_field(mk(513, 513, 0, 513))
    chk("第三轮未命中原样重写 → warn", j["level"] == "warn", j["verdict"])
    j = judge_field(mk(513, 513, 0, 0))
    chk("第三轮完全未命中 → warn", j["level"] == "warn", j["verdict"])
    r = mk(513, 513, 513, 0)
    r.pop("warm2")
    j = judge_field(r)
    chk("两轮模式（无 warm2）仍可判定", j["level"] == "ok" and j["w2_present"] is False, j["verdict"])

    print("自检 4b：1h 档只看档位证据，不看「等待后仍命中」")
    # 关键回归：5m 桶活过等待时间 —— 两侧只有 5m 字段，读数却 >0（旧逻辑判 ok，实为降级）
    j = judge_field(mk(513, 513, 513, 0, ttl="1h", wait=330))
    chk("只有 5m 档证据 + 等待后仍命中 → bad（旧口径会误判成 1h 生效）",
        j["level"] == "bad" and "无 1h 档位证据" in j["verdict"], j["verdict"])
    j = judge_field(mk(513, 513, 513, 0, ttl="1h", wait=330, h1="513", tier1h=513))
    chk("有 1h 档证据 + 等待后仍命中 → ok（1h 桶存活）",
        j["level"] == "ok" and "1h 档已建立" in j["verdict"] and "存活" in j["verdict"],
        j["verdict"])
    j = judge_field(mk(513, 0, 0, 0, ttl="1h", wait=330, h1="513", tier1h=513))
    chk("有 1h 档证据但等待后读不到 → bad（1h 桶未存活）",
        j["level"] == "bad" and "未存活" in j["verdict"], j["verdict"])
    j = judge_field(mk(513, 513, 513, 0, ttl="1h", wait=330, no_tier=True))
    chk("上游无任何档位字段 → unproven（不误判降级）",
        j["level"] == "unproven" and "无法取证" in j["verdict"], j["verdict"])
    chk("1h 判定结果带档位证据明细", (judge_field(mk(513, 513, 513, 0, ttl="1h", wait=330,
                                                     h1="513", tier1h=513))["tier_1h"] or {})
        .get("cold", {}).get("evidence") == 513)

    print("自检 5：功能四（5m 写入 → 同前缀 1h 再写）判定")
    def mkup(w5, w1, w1r, r3r, h1="512", h1_body=0, r3write=0, code1=200, code3=200,
             no_tier=False):
        def rec(write, read, code=200, hdr1=None, tier_body=0):
            if no_tier:
                return dict(state="x", status_code=code, error=None, elapsed_ms=1,
                            ttft_ms=1, headers={}, header_5m=None, header_1h=None,
                            header_has_5m=False, header_has_1h=False,
                            usage_source="json", usage={}, usage_tier={},
                            cache={"write": write, "read": read, "prompt": 1600,
                                   "output": 1, "hit_rate": None})
            tier = {}
            if hdr1 is not None:
                tier["cache_creation.ephemeral_1h_input_tokens"] = h1_body
                tier["cache_creation.ephemeral_5m_input_tokens"] = 1
            return dict(state="x", status_code=code, error=None, elapsed_ms=1, ttft_ms=1,
                        headers={}, header_5m="512" if hdr1 is None else "0",
                        header_1h=hdr1 or "0",
                        header_has_5m=True, header_has_1h=True,
                        usage_source="json", usage={}, usage_tier=tier,
                        cache={"write": write, "read": read, "prompt": 1600, "output": 1,
                               "hit_rate": None})
        return dict(protocol="chat", arm="STREAM", channel="0", prefix_tokens_cfg=1600,
                    rewrite_gap_seconds=1.0, wait_seconds=301.0,
                    write_5m=rec(w5, 0),
                    write_1h=rec(w1, w1r, code=code1, hdr1=h1),
                    read_1h=dict(rec(0, r3r, code=code3), cache={"write": r3write,
                                                                 "read": r3r,
                                                                 "prompt": 1600,
                                                                 "output": 1,
                                                                 "hit_rate": None}))

    j = judge_upgrade(mkup(512, 0, 512, 512))
    chk("5m 写 512 → 1h 再写建桶（读 512 写 0）→ 等待后仍命中 → ok",
        j["level"] == "ok" and "1h 档已建立" in j["verdict"], j["verdict"])
    j = judge_upgrade(mkup(512, 512, 512, 512))
    chk("1h 再写命中且重复写入 → warn", j["level"] == "warn", j["verdict"])
    j = judge_upgrade(mkup(512, 0, 0, 512, h1="0"))
    chk("头与 body 都无 1h 证据（降级 5m）→ bad",
        j["level"] == "bad" and "降级" in j["verdict"], j["verdict"])
    j = judge_upgrade(mkup(512, 0, 512, 0))
    chk("1h 建立但等待后读不到 → bad",
        j["level"] == "bad" and "未存活" in j["verdict"], j["verdict"])
    j = judge_upgrade(mkup(0, 0, 0, 0))
    chk("5m 写入量为 0 → warn（怀疑前缀门槛，不误判 1h）",
        j["level"] == "warn" and "门槛" in j["verdict"], j["verdict"])
    j = judge_upgrade(mkup(512, 512, 0, 512, code1=500))
    chk("R2 请求失败 → error（不作缓存结论）", j["level"] == "error", j["verdict"])
    j = judge_upgrade(mkup(512, 0, 512, 512, no_tier=True))
    chk("上游无任何档位字段（头与 usage 都无）→ unproven，不误判降级",
        j["level"] == "unproven" and "无法取证" in j["verdict"], j["verdict"])

    print("\n自检结果：%s" % ("全部通过" if ok else "存在失败项"))
    return 0 if ok else 1


# ---------------------------------------------------------------- 主流程
def main():
    global MODEL, MAX_OUT, MAX_OUT_STREAM_MESSAGES, PREFIX_TOKENS
    ap = argparse.ArgumentParser()
    ap.add_argument("--self-test", action="store_true",
                    help="离线自检：校验前缀长度/输出上限/三轮判定，不联网、不请求网关")
    ap.add_argument("--channels", nargs="+", default=["421", "424", "432"])
    ap.add_argument("--model", default=None,
                    help="被测模型名，缺省用 MODEL 常量（kimi-k3.1-pro）；跨模型渠道需显式指定")
    ap.add_argument("--workers", type=int, default=24)
    ap.add_argument("--repeat", type=int, default=1, help="功能三每个组合重复次数")
    ap.add_argument("--only", choices=["all", "mode", "field", "upgrade"], default="all",
                    help="all=功能二+功能三；mode=参数放行；field=缓存写入字段；"
                         "upgrade=变分支（5m 写入 → 同前缀 1h 再写 → 等过 5m 有效期后 1h 复读）")
    ap.add_argument("--protos", nargs="+", default=list(PROTOS),
                    choices=list(PROTOS),
                    help="只跑指定协议（默认三协议全跑）。用于上游某协议整体不可用的渠道，"
                         "例如 319 的 /v1/responses 恒 400 field messages is required")
    ap.add_argument("--arms", nargs="+", default=None,
                    choices=[a[0] for a in ARMS],
                    help="只跑指定流式臂（默认两臂全跑）。用于只关心非流式"
                         "（NONSTREAM）或只关心流式（STREAM）的定点复现")
    ap.add_argument("--ttls", nargs="+", default=["5m", "1h"], choices=["5m", "1h"])
    ap.add_argument("--wait-1h", type=int, default=330,
                    help="1h 档写后等待秒数（默认 330；5m 块实测寿命 301~302s，"
                         "低于 310 会把 5m 桶未过期误读成 1h）")
    ap.add_argument("--prefix-tokens", type=int, default=None,
                    help="缓存前缀目标长度（token），默认 %d；验证真实缓存写入建议 ≥1024"
                         % PREFIX_TOKENS)
    ap.add_argument("--max-out", type=int, default=None,
                    help="三协议统一的输出上限，默认 %d" % MAX_OUT)
    ap.add_argument("--max-out-stream-messages", type=int, default=None,
                    help="单独指定 Messages 流式的输出上限（默认与 --max-out 相同）；"
                         "仅当把 --max-out 压到极小值做对照、该臂拿不到 message_delta "
                         "的 usage 时才需要，可设 32")
    ap.add_argument("--no-warm2", action="store_true",
                    help="跳过第三轮「热读热写」，退回原来的冷写+热读两轮")
    ap.add_argument("--no-thinking-disable", action="store_true",
                    help="messages 请求不发送 thinking:{type:disabled}；"
                         "用于上游不支持关思考的渠道（实测 319 直接 400 "
                         "thinking_disable_not_supported）")
    ap.add_argument("--prefix-in-user", action="store_true",
                    help="messages 把缓存前缀装进 messages[0].content 的 text 块并挂 "
                         "cache_control，而不是放 system；用于上游丢弃 system 的渠道"
                         "（实测 319：system 里 2k token 不计入 input_tokens）")
    ap.add_argument("--gateway", default=None,
                    help="被测网关基址，缺省用 GATEWAY 常量（https://pinducloud.com.cn）。"
                         "指向非品度网关时配合 --key 使用，例如 tokencn 的 "
                         "https://tokencn.cn/api/aistore/v1")
    ap.add_argument("--key", default=None,
                    help="直接指定 API Key（不写入落盘文件）。用于非品度网关，"
                         "此时跳过渠道号占位路由；不给则按 --channels 走 pinned_key")
    ap.add_argument("--out", default=None)
    args = ap.parse_args()

    if args.self_test:
        return self_test()

    global THINKING_DISABLE, PREFIX_IN_USER, GATEWAY, pinned_key
    if args.no_thinking_disable:
        THINKING_DISABLE = False
    if args.prefix_in_user:
        PREFIX_IN_USER = True

    if args.gateway:
        # build() 内部自行拼 /v1/<path>，故网关基址必须剥掉尾部 /v1
        GATEWAY = args.gateway[:-3] if args.gateway.endswith("/v1") else args.gateway
    if args.model:
        MODEL = args.model
    if args.max_out is not None:
        MAX_OUT = args.max_out
    if args.max_out_stream_messages is not None:
        MAX_OUT_STREAM_MESSAGES = args.max_out_stream_messages
    if args.prefix_tokens is not None:
        PREFIX_TOKENS = args.prefix_tokens

    ttls = [(t, (args.wait_1h if t == "1h" else 0), note)
            for t, _, note in TTL_CASES if t in args.ttls]

    if args.key:
        # 直连网关：无渠道号占位语义，key 原样使用
        raw_key = args.key
        pinned_key = lambda raw, channel: raw
        keys = {c: raw_key for c in args.channels}
    else:
        raw_key = get_relay_key()
        keys = {c: pinned_key(raw_key, c) for c in args.channels}
    started = datetime.now().isoformat(timespec="seconds")
    _scope = ("变分支 5m 写→1h 再写→等 %ss 复读" % args.wait_1h
              if args.only == "upgrade" else
              ("两轮（冷写+热读）" if args.no_warm2 else "三轮（冷写+热读+热读热写）"))
    print("[%s] 多渠道缓存写入功能测试 | 渠道=%s 模型=%s 并发=%d 重复=%d 档位=%s 范围=%s"
          " 前缀=%d token 输出=%d%s %s"
          % (started, args.channels, MODEL, args.workers, args.repeat,
             [t for t, _, _ in ttls], args.only, PREFIX_TOKENS, MAX_OUT,
             "（Messages 流式 %d）" % MAX_OUT_STREAM_MESSAGES
             if MAX_OUT_STREAM_MESSAGES is not None else "",
             _scope))

    mode_tasks, field_tasks, upgrade_tasks = [], [], []
    arms = [a for a in ARMS if not args.arms or a[0] in args.arms]
    for ch in args.channels:
        if args.only in ("all", "mode"):
            for proto in args.protos:
                for mode, expect, note in MODE_CASES:
                    if not mode_should_run(proto, mode):
                        continue
                    mode_tasks.append((ch, proto, mode, expect, note))
        if args.only in ("all", "field"):
            for proto in args.protos:
                for arm, stream, inc in arms:
                    for ttl, wait_s, _ in ttls:
                        for _ in range(args.repeat):
                            field_tasks.append((ch, proto, arm, stream, inc, ttl, wait_s))
        if args.only == "upgrade":
            # 变分支不按 --repeat 复制：它是「同一条前缀上的三轮时序」，
            # 复制会得到多条互不相同的前缀，测不到要回答的问题。
            for proto in args.protos:
                for arm, stream, inc in arms:
                    upgrade_tasks.append((ch, proto, arm, stream, inc, args.wait_1h))

    total = len(mode_tasks) + len(field_tasks) + len(upgrade_tasks)
    waiters = [t[6] for t in field_tasks if t[6] > 0]
    per_ch = len(mode_tasks) // max(len(args.channels), 1) if mode_tasks else 0
    if upgrade_tasks and not field_tasks:
        _phases = ("两步并发：R1 5m 写 + R2 1h 再写 → 到点并发 R3 1h 复读"
                   "（预计约 %d 秒）" % (args.wait_1h + 60))
    elif args.no_warm2:
        _phases = "两阶段并发：全部冷写并发 → 到点并发热读"
    else:
        _phases = "三阶段并发：全部冷写并发 → 到点并发热读 → 紧接着热读热写"
    _eta = (args.wait_1h + 60) if (upgrade_tasks and not field_tasks) else \
           (max(waiters) if waiters else 0) + (60 if args.no_warm2 else 90)
    print("功能二（参数放行，%d 项/渠道）%d 项 + 功能三（缓存写入字段）%d 项"
          " + 功能四（5m 写→1h 再写）%d 项 = 共 %d 项"
          "（其中等待型 %d 项；%s，预计耗时约 %d 秒）"
          % (per_ch, len(mode_tasks), len(field_tasks), len(upgrade_tasks), total,
             len(waiters) + len(upgrade_tasks), _phases, _eta))

    mode_res, field_res, upgrade_res = [], [], []
    _lock = threading.Lock()
    mc = [0]
    cc = [0]
    wn = [0]
    w2n = [0]
    uc = [0]
    ur = [0]
    ctxs_all = field_tasks

    def work_mode(t):
        ch, proto, mode, expect, note = t
        try:
            r = task_mode(ch, keys[ch], proto, mode, expect, note)
        except Exception as e:
            r = dict(kind="mode", channel=ch, protocol=proto, mode=mode, expect=expect,
                     actual=None, verdict="执行异常", fatal=str(e))
        with _lock:
            mc[0] += 1
            n = mc[0]
        print("  [参数放行 %d/%d] %s/%-9s %-11s -> %-4s %s"
              % (n, len(mode_tasks), ch, proto, mode, r.get("actual"), r.get("verdict")))
        return r

    def work_cold(ctx):
        try:
            do_cold(ctx)
        except Exception as e:
            ctx["cold"] = dict(cache={}, status_code=None, usage_tier={},
                               usage_source="none", error=str(e))
            ctx["_cold_done"] = time.time()
        c = (ctx.get("cold") or {}).get("cache") or {}
        with _lock:
            cc[0] += 1
            n = cc[0]
        print("  [冷写 %d/%d] %s/%-9s %-9s ttl=%-2s write=%s"
              % (n, len(ctxs_all), ctx["channel"], ctx["protocol"], ctx["arm"],
                 ctx["ttl"], c.get("write")))
        return ctx

    def work_warm(ctx):
        try:
            do_warm(ctx)
        except Exception as e:
            ctx["warm"] = dict(cache={}, status_code=None, usage_tier={},
                               usage_source="none", error=str(e))
            ctx["wait_seconds"] = 0.0
        with _lock:
            wn[0] += 1
            n = wn[0]
        wv = (ctx.get("warm") or {}).get("cache") or {}
        print("  [热读 %d/%d] %s/%-9s %-9s ttl=%-2s wait=%-6s read=%-6s write=%-6s"
              % (n, len(ctxs_all), ctx["channel"], ctx["protocol"], ctx["arm"], ctx["ttl"],
                 ctx.get("wait_seconds"), wv.get("read"), wv.get("write")))

        # 第三轮必须紧跟本场景自己的热读，不能等所有场景的热读都结束——
        # 否则 5m 场景的 warm2 会被 1h 场景的 300s 等待拖成「301 秒后再发」，
        # 「热读热写」就退化成又一轮冷启动探测（实测踩过这个坑）。
        if not args.no_warm2:
            try:
                do_warm2(ctx)
            except Exception as e:
                ctx["warm2"] = dict(cache={}, status_code=None, usage_tier={},
                                    usage_source="none", error=str(e))
                ctx["warm2_gap_seconds"] = 0.0
            with _lock:
                w2n[0] += 1
                m = w2n[0]
            w2v = (ctx.get("warm2") or {}).get("cache") or {}
            print("  [热读热写 %d/%d] %s/%-9s %-9s ttl=%-2s gap=%-5s w2read=%-6s "
                  "w2write=%-5s"
                  % (m, len(ctxs_all), ctx["channel"], ctx["protocol"], ctx["arm"],
                     ctx["ttl"], ctx.get("warm2_gap_seconds"),
                     w2v.get("read"), w2v.get("write")))
        ctx.pop("_payload", None)
        ctx.pop("_headers", None)
        ctx["judge"] = judge_field(ctx)
        return ctx

    def work_upgrade_write(ctx):
        """功能四 R1+R2：写完 5m 立刻在同一 worker 里改 1h 档再写，保证「紧接」不被排队拉长。"""
        try:
            do_upgrade_write_5m(ctx)
            do_upgrade_write_1h(ctx)
        except Exception as e:
            for k in ("write_5m", "write_1h"):
                ctx.setdefault(k, dict(cache={}, status_code=None, usage_tier={},
                                       usage_source="none", error=str(e)))
            ctx["_r1_done"] = ctx.get("_r1_done") or time.time()
            ctx["_r2_done"] = time.time()
            ctx["rewrite_gap_seconds"] = ctx.get("rewrite_gap_seconds") or 0.0
        w5 = (ctx.get("write_5m") or {}).get("cache") or {}
        w1 = (ctx.get("write_1h") or {}).get("cache") or {}
        e1 = tier_evidence(ctx.get("write_1h") or {}, "1h")
        with _lock:
            uc[0] += 1
            n = uc[0]
        print("  [5m 写→1h 再写 %d/%d] %s/%-9s %-9s 5m写=%-5s | 1h再写 写=%-5s 读=%-5s "
              "间隔=%-4ss 1h证据=%s"
              % (n, len(upgrade_tasks), ctx["channel"], ctx["protocol"], ctx["arm"],
                 w5.get("write"), w1.get("write"), w1.get("read"),
                 ctx.get("rewrite_gap_seconds"), e1["evidence"]))
        return ctx

    def work_upgrade_read(ctx):
        """功能四 R3：等过 5m 有效期后再以 1h 档复读，并出判定。"""
        try:
            do_upgrade_read_1h(ctx)
        except Exception as e:
            ctx["read_1h"] = dict(cache={}, status_code=None, usage_tier={},
                                  usage_source="none", error=str(e))
            ctx["wait_seconds"] = 0.0
        c3 = (ctx.get("read_1h") or {}).get("cache") or {}
        with _lock:
            ur[0] += 1
            n = ur[0]
        print("  [1h 复读 %d/%d] %s/%-9s %-9s wait=%-6ss 读=%-6s 写=%-6s"
              % (n, len(upgrade_tasks), ctx["channel"], ctx["protocol"], ctx["arm"],
                 ctx.get("wait_seconds"), c3.get("read"), c3.get("write")))
        ctx.pop("_p5", None)
        ctx.pop("_p1", None)
        ctx.pop("_headers", None)
        ctx["judge"] = judge_upgrade(ctx)
        return ctx

    pool = ThreadPoolExecutor(max_workers=max(args.workers, 4))
    try:
        # 阶段一：功能二 + 功能三冷写，全部并发
        futs = [pool.submit(work_mode, t) for t in mode_tasks]
        ctxs = [make_field_ctx(ch, keys[ch], proto, arm, stream, inc, ttl, wait_s)
                for ch, proto, arm, stream, inc, ttl, wait_s in field_tasks]
        cfuts = [pool.submit(work_cold, c) for c in ctxs]
        for f in as_completed(futs):
            r = f.result()
            if r.get("kind") == "mode":
                mode_res.append(r)
        for f in as_completed(cfuts):
            f.result()

        # 阶段二：按「冷写结束时刻 + 档位等待时长」到点并发热读
        ctxs.sort(key=lambda c: (c.get("_cold_done") or 0) + (c.get("wait_cfg") or 0))
        wfuts = []
        for c in ctxs:
            due = (c.get("_cold_done") or 0) + (c.get("wait_cfg") or 0)
            gap = due - time.time()
            if gap > 0:
                time.sleep(gap)
            wfuts.append(pool.submit(work_warm, c))
        for f in as_completed(wfuts):
            f.result()

        # 阶段三并入了 work_warm（第三轮紧跟各自热读），此处只需收集结果
        if args.no_warm2:
            for c in ctxs:
                c.pop("_payload", None)
                c.pop("_headers", None)
                c["judge"] = judge_field(c)
                field_res.append(c)
        else:
            field_res.extend(ctxs)

        # 阶段四（功能四，仅 --only upgrade）：R1 5m 写 + R2 1h 再写先全部并发
        if upgrade_tasks:
            uctxs = [make_upgrade_ctx(ch, keys[ch], proto, arm, stream, inc, wait_s)
                     for ch, proto, arm, stream, inc, wait_s in upgrade_tasks]
            ufuts = [pool.submit(work_upgrade_write, c) for c in uctxs]
            for f in as_completed(ufuts):
                f.result()
            # 再到点并发 R3：锚点取 R1 结束时刻（5m 块建立时刻），不是 R2
            uctxs.sort(key=lambda c: (c.get("_r1_done") or 0) + (c.get("wait_cfg") or 0))
            rfuts = []
            for c in uctxs:
                due = (c.get("_r1_done") or 0) + (c.get("wait_cfg") or 0)
                gap = due - time.time()
                if gap > 0:
                    time.sleep(gap)
                rfuts.append(pool.submit(work_upgrade_read, c))
            for f in as_completed(rfuts):
                f.result()
            upgrade_res.extend(uctxs)
    finally:
        pool.shutdown(wait=True)

    pidx = {p: i for i, p in enumerate(PROTOS)}
    midx = {m: i for i, (m, _, _) in enumerate(MODE_CASES)}
    aidx = {a: i for i, (a, _, _) in enumerate(ARMS)}
    tidx = {t: i for i, (t, _, _) in enumerate(TTL_CASES)}
    mode_res.sort(key=lambda x: (args.channels.index(x["channel"]),
                                 pidx.get(x["protocol"], 9), midx.get(x["mode"], 9)))
    field_res.sort(key=lambda x: (args.channels.index(x["channel"]),
                                  pidx.get(x["protocol"], 9),
                                  tidx.get(x.get("ttl"), 9),
                                  aidx.get(x["arm"], 9)))
    upgrade_res.sort(key=lambda x: (args.channels.index(x["channel"]),
                                    pidx.get(x["protocol"], 9),
                                    aidx.get(x["arm"], 9)))

    # 落盘前剔除内部私有键（_key 含真实凭据、_cold_done 与 _headers 属运行期状态）
    field_res = [{k: v for k, v in r.items() if not k.startswith("_")} for r in field_res]
    mode_res = [{k: v for k, v in r.items() if not k.startswith("_")} for r in mode_res]
    upgrade_res = [{k: v for k, v in r.items() if not k.startswith("_")} for r in upgrade_res]

    payload = {
        "meta": {
            "suite": "多渠道缓存写入功能测试",
            "gateway": GATEWAY, "model": MODEL, "channels": args.channels,
            "started_at": started,
            "finished_at": datetime.now().isoformat(timespec="seconds"),
            "max_out": MAX_OUT, "max_out_stream_messages": MAX_OUT_STREAM_MESSAGES,
            "prefix_tokens": PREFIX_TOKENS, "rounds": 2 if args.no_warm2 else 3,
            "repeat": args.repeat, "workers": args.workers,
            "protos": list(args.protos), "arms": [a[0] for a in ARMS],
            "ttls": [t for t, _, _ in ttls],
            "ttl_cases": [{"ttl": t, "wait_seconds": w, "note": n} for t, w, n in ttls],
            "upgrade_steps": [{"step": s, "ttl": t, "note": n} for s, t, n in UPGRADE_STEPS],
            "upgrade_wait_seconds": args.wait_1h if upgrade_tasks else None,
            "mode_cases": [m for m, _, _ in MODE_CASES],
            "prefix_strategy": "每次场景独立随机正文（目标约 %d token，按 %.2f 词/token 折算）"
                               "+ 随机 nonce 前置，避免与历史或其他渠道缓存前缀碰撞"
                               % (PREFIX_TOKENS, TOKENS_PER_WORD),
            "messages_form": {
                "thinking_disable_sent": THINKING_DISABLE,
                "prefix_in_user_content": PREFIX_IN_USER,
            },
        },
        "metric1_mode_validation": mode_res,
        "metric2_cache_write_fields": field_res,
        "metric3_cache_rewrite_1h": upgrade_res,
    }
    os.makedirs(os.path.join(ROOT, "reports"), exist_ok=True)
    default_name = ("_pindu_cache_rewrite_1h_" if args.only == "upgrade"
                    else "_pindu_cache_write_") + "_".join(args.channels) + ".json"
    out = args.out or os.path.join(ROOT, "reports", default_name)
    with open(out, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, indent=2)
    print("\n原始数据 -> %s" % out)
    return out


if __name__ == "__main__":
    main()
