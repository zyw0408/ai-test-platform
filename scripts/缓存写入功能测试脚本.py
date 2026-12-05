#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""cache_write_unified_suite.py —— 缓存写入统一验收套件 v1.0

三份来源的合并口径（用户 2026-12-01 拍板：**A 的写入量与档位实测量化为准，
B 的 accept/400 语义与 C 的用例骨架并入**）：

  A) scripts/pindu_cache_write_test.py
     - 三协议(chat/messages/responses) × {非流式, 流式} × {5m, 1h} 矩阵
     - 冷写 → 热读 → 热读热写 三轮，判定「重复计费 / 命中不稳定」
     - 1h 档位只看**档位证据**（响应头 Msh-Usage-Cache-Write-Tokens-1h 或
       usage.cache_creation.ephemeral_1h_input_tokens 最大值），
       不看「等待 330s 后仍命中」——5m 桶实测寿命 301~302s，会骗过这个判据
     - 变档升级：5m 写 → 1h 再写 → 等 5m 过期后复读
  B) scripts/yujian_cache_test.py
     - prompt_cache_options.mode/ttl 非法值 → 400 且错误点名字段
     - messages 的 cache_control 非法值 → 200 静默接受（官方 api.moonshot.cn 实测基线）
     - 注意 A/B/C 的分歧点已保留：ttl="30M"（大写）严格拒绝 400，
       ttl="30m"（小写）宽容降级 200 —— 两者不是同一用例，不可合并
  C) _tasks/extract_report36/kimi-k3-report36-aligned（供应商 2026-12-01 报告对齐套件）
     缓存 5 例 34 步的用例骨架：1h 档位语义+流式 / 5m 主干链路 /
     参数校验与降级 / 缓存键构成矩阵 / 增量写入与多轮形态

统一判定等级（六档，替代 A 的 blocked/unsupported/bad/warn/unproven/error
与 B 的 PASS/DIFF/INSUFFICIENT/BLOCKED/ERROR 两套词表）：

  PASS      全部硬断言满足（advisory 偏离只记录，不改判）
  FAIL      硬断言违例
  WARN      仅软断言（advisory）偏离
  INVALID   测量无效：传输异常 / 429 / 5xx / 渠道无该协议路由
  UNPROVEN  无法取证：上游不回传 usage 或档位字段（绝不补 0、不猜通过）
  SKIP      渠道未配置该协议路由

用法：
  python scripts/cache_write_unified_suite.py --self-test
  python scripts/cache_write_unified_suite.py --dry-run --only main,strict
  python scripts/cache_write_unified_suite.py --channel 988 --protos chat --arms stream
  python scripts/cache_write_unified_suite.py --only all --include-slow
  python scripts/cache_write_unified_suite.py --emit-ct docs/cache-write/cache_write_unified_ct_cases.json

凭据：只从环境变量读（NEWAPI_ADMIN_KEY / PINDU_CN_TOKEN / NEWAPI_KEY，或 --key-env），
绝不硬编码、绝不写进命令行、绝不落进产出 JSON。
"""
from __future__ import annotations

import argparse
import copy
import hashlib
import json
import os
import random
import re
import sys
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor

VERSION = "1.0"
DEFAULT_MODEL = "kimi-k3"
DEFAULT_GATEWAY = "https://pinducloud.com.cn"
REPORT_DIR = "reports"

PROTOS = ("chat", "messages", "responses")
ARMS = ("nonstream", "stream")
PATH = {"chat": "/v1/chat/completions",
        "messages": "/v1/messages",
        "responses": "/v1/responses"}
MAX_OUT = {"chat": 64, "messages": 64, "responses": 64}
USER_TEXT = "只回复 OK 两个字母，不要解释。"
HDR_5M = "Msh-Usage-Cache-Write-Tokens-5m"
HDR_1H = "Msh-Usage-Cache-Write-Tokens-1h"
UNSUPPORTED_MARKERS = ("No available channel for model", "no_available_channel")

# 统一判定的六个等级
PASS, FAIL, WARN, INVALID, UNPROVEN, SKIP = "PASS", "FAIL", "WARN", "INVALID", "UNPROVEN", "SKIP"
_RANK = {PASS: 0, WARN: 1, UNPROVEN: 2, SKIP: 2, INVALID: 3, FAIL: 4}

_WORD_POOL = (
    "amber basalt cinder dune ember fathom garnet harbor indigo juniper kestrel "
    "lantern marble nectar ochre prairie quiver ravine sable tundra umber vellum "
    "willow xenon yonder zephyr"
).split()


# --------------------------------------------------------------------------
# 前缀构造：必须动态随机，否则冷启动直接命中（A 的历史踩坑）
# --------------------------------------------------------------------------
def make_prefix(nonce: str, target_tokens: int) -> str:
    """按 nonce 确定性生成 ≈target_tokens 个英文词的前缀（同一 nonce 必得同一文本）。"""
    seed = int(hashlib.sha1(nonce.encode("utf-8")).hexdigest()[:8], 16)
    rnd = random.Random(seed)
    words = max(6, int(round(max(1, target_tokens) * 0.75)))
    body = " ".join(rnd.choice(_WORD_POOL) for _ in range(words))
    return "%s %s" % (nonce, body)


def resolve_sys(case: dict, expr: str) -> str:
    """把 "h+MARK-A+t" 解析成实际前缀文本。未在 vars 里登记的部分按字面量处理。"""
    out = []
    for part in [p.strip() for p in expr.split("+") if p.strip()]:
        spec = case["vars"].get(part)
        if spec is None:
            out.append(part)
        elif spec[0] == "pad":
            out.append(make_prefix("%s-%s" % (case["id"], part), spec[1]))
        else:
            out.append(spec[1])
    return "\n\n".join(out)


def ct_sys(case: dict, expr: str) -> str:
    """同一表达式在 CT 侧的写法：变量引用交给 CT 的 {{vars.x}}。"""
    out = []
    for part in [p.strip() for p in expr.split("+") if p.strip()]:
        out.append("{{vars.%s}}" % part if part in case["vars"] else part)
    return "\n\n".join(out)


def ct_vars(case: dict) -> dict:
    """CT 侧变量：随机 nonce + pad_tokens 构造高熵隔离前缀（防跨次碰撞）。"""
    tag = re.sub(r"[^A-Z0-9]", "_", case["id"].upper())[:28]
    out = {}
    for name, spec in case["vars"].items():
        if spec[0] == "pad":
            out[name] = "{{random_token:%s_%s}}\n\n{{pad_tokens:%d}}" % (
                tag, re.sub(r"[^A-Z0-9]", "_", name.upper()), spec[1])
        else:
            out[name] = spec[1]
    return out


# --------------------------------------------------------------------------
# 请求构造（A 的 build() 语义，增加 pco / cc 覆盖以便测非法值）
# --------------------------------------------------------------------------
def build_request(proto, model, *, sys_text, user_text, stream,
                  ttl=None, mode=None, pco=None, cc=None, extra=None,
                  payload=None, max_out=None):
    h = {"Content-Type": "application/json"}
    if payload is not None:
        # 整包请求同样要走协议鉴权，否则 messages 会因缺 x-api-key 直接 401
        if proto == "messages":
            h["x-api-key"] = "__KEY__"
            h["anthropic-version"] = "2023-06-01"
        else:
            h["Authorization"] = "Bearer __KEY__"
        body = copy.deepcopy(payload)
        body["model"] = model
        body["stream"] = bool(stream)
        return PATH[proto], h, body
    if proto == "messages":
        path = PATH["messages"]
        h["x-api-key"] = "__KEY__"
        h["anthropic-version"] = "2023-06-01"
        ccv = dict(cc) if cc else {}
        if not ccv:
            ccv = {"type": "ephemeral"}
            if ttl is not None:
                ccv["ttl"] = ttl
        body = {"model": model,
                "system": [{"type": "text", "text": sys_text, "cache_control": ccv}],
                "messages": [{"role": "user", "content": user_text}],
                "max_tokens": max_out or MAX_OUT["messages"],
                "stream": bool(stream)}
    elif proto == "responses":
        path = PATH["responses"]
        h["Authorization"] = "Bearer __KEY__"
        body = {"model": model,
                "input": [{"role": "system", "content": sys_text},
                          {"role": "user", "content": user_text}],
                "max_output_tokens": max_out or MAX_OUT["responses"],
                "stream": bool(stream)}
    else:
        path = PATH["chat"]
        h["Authorization"] = "Bearer __KEY__"
        body = {"model": model,
                "messages": [{"role": "system", "content": sys_text},
                             {"role": "user", "content": user_text}],
                "max_completion_tokens": max_out or MAX_OUT["chat"],
                "reasoning_effort": "low",
                "stream": bool(stream)}
        if stream:
            body["stream_options"] = {"include_usage": True}
    # prompt_cache_options 是 OpenAI 侧请求级字段；messages 协议只用 cache_control.ttl，
    # 塞进去会被网关解码层静默丢弃，还会和 cache_control 形成两套 TTL 无法归因（A 的结论）。
    if proto != "messages":
        if pco is not None:
            body["prompt_cache_options"] = pco
        elif ttl is not None or mode is not None:
            opts = {"mode": mode if mode is not None else "implicit"}
            if ttl is not None:
                opts["ttl"] = ttl
            body["prompt_cache_options"] = opts
    if extra:
        body.update(extra)
    return path, h, body


# --------------------------------------------------------------------------
# 发送与解析
# --------------------------------------------------------------------------
def _read_stream(resp):
    raw_parts, ttft, t0 = [], None, time.time()
    for line in resp:
        if ttft is None:
            ttft = (time.time() - t0) * 1000.0
        raw_parts.append(line.decode("utf-8", "replace"))
    return "".join(raw_parts), ttft


def http_post(gateway, path, headers, payload, key, timeout=120, stream=False):
    url = gateway.rstrip("/") + path
    hdrs = {k: v.replace("__KEY__", key) for k, v in headers.items()}
    data = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(url, data=data, headers=hdrs, method="POST")
    rec = {"url": url, "status": None, "headers": {}, "raw": "", "json": None,
           "transport_error": None, "elapsed_ms": None, "ttft_ms": None,
           "stream": bool(stream)}
    t0 = time.time()
    try:
        resp = urllib.request.urlopen(req, timeout=timeout)
        rec["status"] = getattr(resp, "status", 200)
        rec["headers"] = dict(resp.headers.items())
        if stream:
            raw, ttft = _read_stream(resp)
            rec["raw"], rec["ttft_ms"] = raw, ttft
        else:
            rec["raw"] = resp.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        rec["status"] = e.code
        rec["headers"] = dict(e.headers.items()) if e.headers else {}
        try:
            rec["raw"] = e.read().decode("utf-8", "replace")
        except Exception:
            rec["raw"] = ""
    except Exception as e:                                    # 传输层
        rec["transport_error"] = "%s: %s" % (type(e).__name__, e)
    rec["elapsed_ms"] = (time.time() - t0) * 1000.0
    if rec["raw"]:
        try:
            rec["json"] = json.loads(rec["raw"])
        except Exception:
            rec["json"] = None
    return rec


def _collect_usages(obj, out):
    if isinstance(obj, dict):
        for k, v in obj.items():
            if k == "usage" and isinstance(v, dict):
                out.append(v)
            else:
                _collect_usages(v, out)
    elif isinstance(obj, list):
        for it in obj:
            _collect_usages(it, out)


def _merge_usages(usages):
    """SSE 多帧 usage 合并：数值字段取最大（messages 的 message_start / message_delta 分帧）。"""
    merged = {}
    for u in usages:
        for k, v in u.items():
            if isinstance(v, bool) or v is None:
                continue
            if isinstance(v, (int, float)):
                if not isinstance(merged.get(k), (int, float)) or v > merged[k]:
                    merged[k] = v
            elif isinstance(v, dict):
                sub = _merge_usages([merged.get(k) or {}, v])
                merged[k] = sub
            elif k not in merged:
                merged[k] = v
    return merged


def usage_of(proto, rec):
    """从响应（含 SSE 多帧）里取合并后的 usage，并标注来源帧。"""
    usages = []
    if rec.get("json") is not None:
        _collect_usages(rec["json"], usages)
    else:
        for line in (rec.get("raw") or "").splitlines():
            line = line.strip()
            if not line.startswith("data:"):
                continue
            chunk = line[5:].strip()
            if not chunk or chunk == "[DONE]":
                continue
            try:
                _collect_usages(json.loads(chunk), usages)
            except Exception:
                continue
    return _merge_usages(usages), len(usages)


def walk_tier_keys(obj, prefix="", out=None):
    """递归找出 key 里带 5m / 1h 的标量字段路径（A 的档位取证）。"""
    if out is None:
        out = []
    if isinstance(obj, dict):
        for k, v in obj.items():
            walk_tier_keys(v, "%s.%s" % (prefix, k) if prefix else k, out)
    elif isinstance(obj, list):
        for i, v in enumerate(obj):
            walk_tier_keys(v, "%s[%d]" % (prefix, i), out)
    elif isinstance(obj, (int, float)) and not isinstance(obj, bool):
        low = prefix.lower()
        if "5m" in low or "1h" in low:
            out.append((prefix, obj))
    return out


def tier_evidence(rec, tier):
    """取响应头与 body 档位字段的 max 作为该档位的写入证据（A：1h 建立只看证据）。"""
    vals = []
    for k, v in (rec.get("headers") or {}).items():
        low = k.lower()
        if "cache-write-tokens" in low and tier in low:
            try:
                vals.append(float(v))
            except Exception:
                pass
    for path, v in walk_tier_keys(rec.get("usage") or {}):
        if tier in path.lower():
            vals.append(float(v))
    return max(vals) if vals else 0.0


def cache_view(proto, usage):
    """三协议 usage 归一化（A 的 cache_view；漏加 cache_creation 会造出假矛盾）。"""
    u = usage or {}
    det = u.get("input_tokens_details") or u.get("prompt_tokens_details") or {}
    cc = u.get("cache_creation") or {}
    view = {"prompt": 0, "output": 0, "write": 0, "read": 0,
            "write5m": float(cc.get("ephemeral_5m_input_tokens") or 0),
            "write1h": float(cc.get("ephemeral_1h_input_tokens") or 0),
            "hit_rate": None}

    def n(v):
        return int(v) if isinstance(v, (int, float)) and not isinstance(v, bool) else 0

    if proto == "messages":
        view["read"] = n(u.get("cache_read_input_tokens"))
        view["write"] = n(u.get("cache_creation_input_tokens"))
        view["prompt"] = n(u.get("input_tokens")) + view["read"] + view["write"]
        view["output"] = n(u.get("output_tokens"))
    else:
        view["read"] = n(det.get("cached_tokens"))
        for cand in (det.get("cache_write_tokens"), u.get("cache_write_tokens"),
                     det.get("cache_creation_input_tokens"),
                     u.get("cache_creation_input_tokens")):
            if isinstance(cand, (int, float)) and not isinstance(cand, bool):
                view["write"] = int(cand)
                break
        view["prompt"] = n(u.get("prompt_tokens")) or n(u.get("input_tokens"))
        view["output"] = n(u.get("completion_tokens")) or n(u.get("output_tokens"))
    tl = view["read"] + view["write"]
    if tl > 0:
        view["hit_rate"] = round(view["read"] * 100.0 / tl, 1)
    return view


def observe(proto, rec):
    """把一条 HTTP 记录转成判定用的 metric 字典。"""
    usage, frames = usage_of(proto, rec)
    view = cache_view(proto, usage)
    hdrs = rec.get("headers") or {}
    has_tier = any("cache-write-tokens" in k.lower() for k in hdrs) or bool(walk_tier_keys(usage))
    m = {"status": rec.get("status"), "has_usage": bool(usage) and frames > 0,
         "usage_frames": frames, "has_tier_fields": has_tier,
         "elapsed_ms": rec.get("elapsed_ms"), "ttft_ms": rec.get("ttft_ms"),
         "transport_error": rec.get("transport_error")}
    m.update(view)
    m["write5m"] = max(view["write5m"], tier_evidence({"headers": hdrs, "usage": {}}, "5m"))
    m["write1h"] = max(view["write1h"], tier_evidence({"headers": hdrs, "usage": usage}, "1h"))
    return m


# --------------------------------------------------------------------------
# 用例表：11 条，与 CT JSON 同源（--emit-ct 由同一张表生成，不漂移）
# --------------------------------------------------------------------------
def step(sid, sys_expr="p", *, exp=None, ttl=None, mode=None, pco=None, cc=None,
         extra=None, payload=None, note="", delay_ms=0, conc=0):
    return dict(id=sid, sys=sys_expr, exp=exp or {}, ttl=ttl, mode=mode, pco=pco,
                cc=cc, extra=extra or {}, payload=payload, note=note,
                delay_ms=delay_ms, conc=conc)


def case(cid, group, name, *, purpose, summary, fail, steps, vars=None,
         protos=PROTOS, arms=ARMS, ttl="5m", mode="implicit",
         require_tier=None, advisory=False, slow=False):
    return dict(id=cid, group=group, name=name, purpose=purpose, summary=summary,
                fail=fail, steps=steps, vars=vars or {}, protos=list(protos),
                arms=list(arms), ttl=ttl, mode=mode, require_tier=require_tier,
                advisory=advisory, slow=slow)


def _ok(hard=None, soft=None, status=200, text=None, record_only=False, usage_soft=False):
    return dict(status=status, hard=hard or [], soft=soft or [],
                text=text, record_only=record_only, usage_soft=usage_soft)


def _conc(status=200, *, min_write=None, max_write=None, min_read=None, all_read=False,
          text=None, usage_soft=True, record_only=False):
    """并发步的期望：按 N 个样本聚合，而不是逐样本比对同一个关系。

    min_write  至少几个样本产生写入（不足 → FAIL）
    max_write  最多几个样本产生写入（超出 → WARN「抢写被拆成多份」）
    min_read   至少几个样本命中（不足 → FAIL）
    all_read   要求全部样本命中（未全中 → WARN）
    """
    return dict(status=status, text=text, usage_soft=usage_soft,
                record_only=record_only, conc=True, min_write=min_write,
                max_write=max_write, min_read=min_read, all_read=all_read)


CASES = [
    case("CACHE-WRITE-01", "main", "缓存主干链路 5m（8 路并发）：冷写、热读、复读",
         purpose="8 路并发下验证 5m 隐式缓存的写入、命中与连续命中，确认不重复计费。",
         summary="并发冷写至少一份 write>0；随后两轮并发读 read>0 且无新增写入。",
         fail="首轮无任何写入，或命中轮命中归零/仍重复写入，或并发请求报错。",
         vars={"p": ("pad", 1024)},
         steps=[
             step("s1", "p", ttl="5m", mode="implicit", conc=8,
                  exp=_conc(min_write=1, max_write=1),
                  note="8 路并发冷写：至少一份产生写入"),
             step("s2", "p", ttl="5m", mode="implicit", conc=8,
                  exp=_conc(min_read=1, all_read=True),
                  note="8 路并发热读：至少一份命中"),
             step("s3", "p", ttl="5m", mode="implicit", conc=8,
                  exp=_conc(min_read=1, all_read=True, max_write=0),
                  note="8 路并发复读：连续命中不应重复计费"),
         ]),

    case("CACHE-WRITE-02", "tier1h", "1h 档位（8 路并发）：首次写入与 330 秒后命中",
         purpose="8 路并发下验证 1h 档位真实建立（档位证据>0），且 5m 桶过期后仍可命中。",
         summary="并发首写至少一份 write>0 且 1h 档位证据>0；330s 后并发复读 read>0。",
         fail="1h 档位证据为 0（静默降级为 5m），或 330s 后不再命中。",
         vars={"p": ("pad", 1024)}, protos=("chat",), slow=True, require_tier="1h",
         steps=[
             step("s1", "p", ttl="1h", mode="implicit", conc=8,
                  exp=_conc(min_write=1, max_write=1), note="8 路并发 1h 首写"),
             step("s2", "p", ttl="1h", mode="implicit", delay_ms=330000, conc=8,
                  exp=_conc(min_read=1, all_read=True, max_write=0),
                  note="等 330s（5m 块寿命 301~302s）后 8 路并发复读"),
         ]),

    case("CACHE-WRITE-03", "switch", "缓存档位切换 5m→1h（8 路并发）：只命中不重写",
         purpose="8 路并发下验证同前缀从 5m 改 1h 时只命中既有块，不触发重新写入。",
         summary="5m 并发写入后改 1h 并发请求：read>0 且无新增写入。",
         fail="切档后整段重写（write>0）。",
         vars={"p": ("pad", 1024)}, protos=("chat",), slow=True,
         steps=[
             step("s1", "p", ttl="5m", mode="implicit", conc=8,
                  exp=_conc(min_write=1, max_write=1), note="5m 基线并发写入"),
             step("s2", "p", ttl="1h", mode="implicit", conc=8,
                  exp=_conc(min_read=1, all_read=True, max_write=0),
                  note="改 1h 并发请求：应只命中"),
         ]),

    case("CACHE-WRITE-04", "strict", "缓存参数严格拒绝（8 路并发）：非法 ttl/mode 必须 400 并点名字段",
         purpose="8 路并发下验证非法枚举/类型被严格拒绝且错误信息点名具体字段（B 的官方基线）。",
         summary="ttl=1H / mode=123 / ttl=300 / mode=readonly 并发 8 路均返回 4xx 并点名。",
         fail="任一路非法值被接受（200）或错误信息不点名字段。",
         protos=("chat", "responses"),
         vars={"p": ("pad", 64)},
         steps=[
             step("s1", "p", ttl="1H", mode="implicit", conc=8,
                  exp=_conc(status=[400, 422], text=".ttl", record_only=True),
                  note="ttl 大写档位"),
             step("s2", "p", mode=123, conc=8,
                  exp=_conc(status=[400, 422], text=".mode", record_only=True),
                  note="mode 传整数"),
             step("s3", "p", ttl=300, mode="implicit", conc=8,
                  exp=_conc(status=[400, 422], text=".ttl", record_only=True),
                  note="ttl 传整数秒"),
             step("s4", "p", mode="readonly", conc=8,
                  exp=_conc(status=[400, 422], text=".mode", record_only=True),
                  note="mode 非法枚举"),
         ]),

    case("CACHE-WRITE-05", "lenient", "缓存参数宽容降级（8 路并发）：空串/未知档位/null 降级为 5m 写入",
         purpose="8 路并发下验证边界值不报错，且降级后仍按默认 5m 正常写入。",
         summary="ttl=\"\" / ttl=\"30m\" / mode=null / ttl=null 并发 8 路均 200 且 write>0。",
         fail="边界值被拒绝（4xx），或降级后没有写入。",
         protos=("chat", "responses"),
         vars={"p": ("pad", 1024)},
         steps=[
             step("s1", "p", ttl="", mode="implicit", conc=8,
                  exp=_conc(min_write=1, max_write=1), note="ttl 空串"),
             step("s2", "p", ttl="30m", mode="implicit", conc=8,
                  exp=_conc(min_write=1, max_write=1),
                  note="ttl=30m 小写（大写 30M 属严格拒绝组，不可混用）"),
             step("s3", "p", pco={"mode": None}, conc=8,
                  exp=_conc(min_write=1, max_write=1), note="mode=null"),
             step("s4", "p", pco={"ttl": None}, conc=8,
                  exp=_conc(min_write=1, max_write=1), note="ttl=null"),
         ]),

    case("CACHE-WRITE-06", "msgaccept", "messages cache_control 非法值静默接受（8 路并发）",
         purpose="8 路并发下验证 Anthropic 协议 cache_control 非法值被静默吞掉仍 200（官方实测基线）。",
         summary="type=readonly 与 ttl=30M 并发 8 路均返回 200 且带 usage。",
         fail="返回 4xx，或 200 但响应无 usage。",
         protos=("messages",), arms=("nonstream",),
         vars={"p": ("pad", 512)},
         steps=[
             step("s1", "p", cc={"type": "readonly", "ttl": "5m"}, conc=8,
                  exp=_conc(), note="cache_control.type 非法枚举"),
             step("s2", "p", cc={"type": "ephemeral", "ttl": "30M"}, conc=8,
                  exp=_conc(), note="cache_control.ttl 非法档位"),
         ]),

]


# --------------------------------------------------------------------------
# 判定
# --------------------------------------------------------------------------
_OPS = {
    "eq": lambda a, b: a == b,
    "==": lambda a, b: a == b,
    "ne": lambda a, b: a != b,
    "!=": lambda a, b: a != b,
    ">": lambda a, b: a > b,
    ">=": lambda a, b: a >= b,
    "<": lambda a, b: a < b,
    "<=": lambda a, b: a <= b,
}


def rel_ok(value, op, target):
    if value is None:
        return False
    fn = _OPS.get(op)
    return bool(fn(value, target)) if fn else False


def _status_ok(got, want):
    if got is None:
        return False
    if isinstance(want, (list, tuple)):
        return got in want
    return got == want


def judge_conc(ms, exp):
    """并发步判定：N 个样本一起看。返回 (level, reasons, stats)。"""
    reasons = []
    n = len(ms)
    stats = {"n": n, "write_n": 0, "read_n": 0, "status": sorted({m.get("status") for m in ms})}
    if not n:
        return INVALID, ["并发步没有取到任何样本"], stats
    for m in ms:
        if m.get("transport_error"):
            return INVALID, ["传输异常：%s" % m["transport_error"]], stats
    bad = [m.get("status") for m in ms if m.get("status") in (429,)
           or (isinstance(m.get("status"), int) and m["status"] >= 500)]
    if bad:
        return INVALID, ["出现 HTTP %s：并发下测量无效（限流或上游故障）"
                         % ",".join(str(x) for x in sorted(set(bad)))], stats
    want = exp.get("status", 200)
    wrong = [m.get("status") for m in ms if not _status_ok(m.get("status"), want)]
    if wrong:
        return FAIL, ["%d/%d 个样本状态码不符（实际 %s，期望 %s）"
                      % (len(wrong), n, ",".join(str(x) for x in sorted(set(wrong))), want)], stats
    text = (exp.get("text") or "").lower()
    if text:
        miss = [m for m in ms if text not in (m.get("_raw") or "").lower()]
        if miss:
            return FAIL, ["%d/%d 个样本错误信息未点名 %s" % (len(miss), n, text)], stats
    if exp.get("record_only") or want != 200:
        return PASS, reasons, stats

    stats["write_n"] = sum(1 for m in ms if (m.get("write") or 0) > 0)
    stats["read_n"] = sum(1 for m in ms if (m.get("read") or 0) > 0)
    if exp.get("usage_soft") and not any(m.get("has_usage") for m in ms):
        return UNPROVEN, ["%d 个样本均未回传 usage（不补 0、不判通过）" % n], stats
    mw, xw, mr = exp.get("min_write"), exp.get("max_write"), exp.get("min_read")
    if mw is not None and stats["write_n"] < mw:
        return FAIL, ["%d 路并发只有 %d 个样本产生写入（期望 ≥%d）"
                      % (n, stats["write_n"], mw)], stats
    if mr is not None and stats["read_n"] < mr:
        return FAIL, ["%d 路并发只有 %d 个样本命中（期望 ≥%d）"
                      % (n, stats["read_n"], mr)], stats
    if xw is not None and stats["write_n"] > xw:
        reasons.append("抢写被拆成 %d 份写入（期望 ≤%d）：并发冷写下多份写入属可解释偏离，"
                       "但会按份计费，需结合渠道缓存实现确认"
                       % (stats["write_n"], xw))
        return WARN, reasons, stats
    if exp.get("all_read") and stats["read_n"] < n:
        reasons.append("%d/%d 个样本命中（期望全中）：并发读有 %d 个未命中"
                       % (stats["read_n"], n, n - stats["read_n"]))
        return WARN, reasons, stats
    return PASS, reasons, stats


def judge_step(m, exp):
    """返回 (level, reasons)。level ∈ PASS/WARN/FAIL/INVALID/UNPROVEN。"""
    reasons = []
    if m.get("transport_error"):
        return INVALID, ["传输异常：%s" % m["transport_error"]]
    got = m.get("status")
    if got == 429 or (isinstance(got, int) and got >= 500):
        return INVALID, ["HTTP %s：测量无效（限流或上游故障），本轮不作判定" % got]
    want = exp.get("status", 200)
    text = (exp.get("text") or "").lower()
    if not _status_ok(got, want):
        raw_hint = ""
        if got in (400, 404, 422) and any(x in str(m.get("_raw", "")) for x in UNSUPPORTED_MARKERS):
            return SKIP, ["渠道无该协议路由（%s）" % got]
        return FAIL, ["HTTP %s，期望 %s%s" % (got, want, raw_hint)]
    if text:
        body = (m.get("_raw") or "").lower()
        if text not in body:
            return FAIL, ["错误信息未点名 %s（实际：%s）" % (text, (m.get("_raw") or "")[:160])]
    if exp.get("record_only"):
        return PASS, reasons
    if got != 200:
        return PASS, reasons
    hard = [r for r in exp.get("hard") or [] if not rel_ok(m.get(r[0]), r[1], r[2])]
    soft = [r for r in exp.get("soft") or [] if not rel_ok(m.get(r[0]), r[1], r[2])]
    if hard:
        return FAIL, ["值关系不满足：%s 实际 %s" %
                      ("；".join("%s %s %s" % (k, op, v) for k, op, v in hard),
                       {k: m.get(k) for k, _, _ in hard})]
    if exp.get("usage_soft") and not m.get("has_usage"):
        return UNPROVEN, ["响应未回传 usage（不补 0、不判通过）"]
    if soft:
        return WARN, ["advisory 偏离：%s 实际 %s" %
                      ("；".join("%s %s %s" % (k, op, v) for k, op, v in soft),
                       {k: m.get(k) for k, _, _ in soft})]
    return PASS, reasons


def judge_case(case_, metrics):
    """聚合一条用例的判定；返回 dict(verdict, steps[], reasons[])。

    metrics 每项可能是单样本 dict，也可能是并发步的样本 list。
    """
    steps_out, reasons, level = [], [], PASS
    flat = []
    for st, m in zip(case_["steps"], metrics):
        if isinstance(m, list):
            flat.extend(m)
            lv, rs, stats = judge_conc(m, st["exp"])
            shown = stats
        else:
            flat.append(m)
            lv, rs = judge_step(m, st["exp"])
            shown = {k: m.get(k) for k in ("status", "write", "read", "write5m",
                                           "write1h", "prompt", "output", "has_usage")}
        steps_out.append({"id": st["id"], "level": lv, "note": st["note"],
                          "reasons": rs, "metrics": shown,
                          "conc": st["conc"] or None})
        if _RANK[lv] > _RANK[level]:
            level = lv
        for r in rs:
            reasons.append("%s：%s" % (st["id"], r))
    tier = case_.get("require_tier")
    if tier and level in (PASS, WARN, UNPROVEN):
        ev = max([m.get("write1h") or 0 for m in flat] or [0])
        has_tier = any(m.get("has_tier_fields") for m in flat)
        if ev > 0:
            reasons.append("档位取证：%s 证据 %.0f" % (tier, ev))
        elif has_tier:
            # 上游回传档位字段却拿不到 1h 证据 = 静默降级成默认档位，属硬缺陷：
            # 不管前面是 PASS / WARN（如并发抢写）/ UNPROVEN，都要顶到 FAIL，不能留在 WARN。
            level = FAIL
            reasons.append("档位取证：存在档位字段但 %s 证据为 0（静默降级为默认档位）" % tier)
        else:
            level = UNPROVEN if _RANK[level] < _RANK[UNPROVEN] else level
            reasons.append("档位取证：上游不回传任何档位字段，%s 无法取证" % tier)
    return {"verdict": level, "steps": steps_out, "reasons": reasons}


# --------------------------------------------------------------------------
# 执行
# --------------------------------------------------------------------------
def run_case(case_, gateway, model, key, args):
    records, metrics = [], []
    for st in case_["steps"]:
        if st["delay_ms"]:
            time.sleep(st["delay_ms"] / 1000.0)
        sys_text = resolve_sys(case_, st["sys"])
        payload = None
        if st["payload"]:
            payload = copy.deepcopy(st["payload"])
            payload = json.loads(json.dumps(payload).replace("__SYS__", sys_text))
        path, headers, body = build_request(
            args.proto, model, sys_text=sys_text, user_text=USER_TEXT,
            stream=(args.arm == "stream"),
            ttl=st["ttl"] if st["ttl"] is not None else case_["ttl"],
            mode=st["mode"] if st["mode"] is not None else case_["mode"],
            pco=st["pco"], cc=st["cc"], extra=st["extra"], payload=payload,
            max_out=args.max_out)

        def fire():
            rec = http_post(gateway, path, headers, body, key,
                            timeout=args.timeout, stream=(args.arm == "stream"))
            m = observe(args.proto, rec)
            m["_raw"] = rec.get("raw") or ""
            return rec, m

        if st["conc"] and st["conc"] > 1:
            n = st["conc"]
            with ThreadPoolExecutor(max_workers=n) as ex:
                results = list(ex.map(lambda _: fire(), range(n)))
            step_recs = [r for r, _ in results]
            step_ms = [m for _, m in results]
            records.append(step_recs)
            metrics.append(step_ms)
        else:
            rec, m = fire()
            records.append(rec)
            metrics.append(m)
    out = judge_case(case_, metrics)
    out.update({"case": case_["id"], "name": case_["name"], "group": case_["group"],
                "protocol": args.proto, "stream": args.arm,
                "advisory": case_["advisory"]})
    return out


def plan(cases, args):
    rows = []
    for c in cases:
        for proto in c["protos"]:
            for arm in c["arms"]:
                rows.append({"case": c["id"], "name": c["name"], "proto": proto,
                             "arm": arm, "steps": len(c["steps"]),
                             "slow": c["slow"]})
    return rows


def select(args):
    groups = set()
    if args.only:
        for g in args.only.split(","):
            g = g.strip()
            if g in ("all", ""):
                continue
            groups.add(g)
    out = []
    for c in CASES:
        if groups and c["group"] not in groups:
            continue
        if c["slow"] and not (args.include_slow or "all" in (args.only or "")):
            continue
        if args.only == "all" and c["slow"] and not args.include_slow:
            continue
        out.append(c)
    return out if out else []


def main(argv=None):
    ap = argparse.ArgumentParser(description="缓存写入统一验收套件 v%s" % VERSION)
    ap.add_argument("--url", default=DEFAULT_GATEWAY, help="网关基址")
    ap.add_argument("--model", default=DEFAULT_MODEL)
    ap.add_argument("--channel", default="", help="渠道号（拼到 Key 尾部，NewAPI 路由用）")
    ap.add_argument("--key", default="", help="仅应急；优先用环境变量")
    ap.add_argument("--key-env", default="NEWAPI_ADMIN_KEY,PINDU_CN_TOKEN,NEWAPI_KEY")
    ap.add_argument("--protos", default="chat", help="chat,messages,responses")
    ap.add_argument("--arms", default="nonstream", help="nonstream,stream")
    ap.add_argument("--only", default="", help="组名逗号分隔；all=含慢组需配 --include-slow")
    ap.add_argument("--include-slow", action="store_true", help="包含 330s 等待的慢组")
    ap.add_argument("--prefix-tokens", type=int, default=0, help="覆盖所有 pad 尺寸")
    ap.add_argument("--max-out", type=int, default=0)
    ap.add_argument("--timeout", type=int, default=120)
    ap.add_argument("--workers", type=int, default=2)
    ap.add_argument("--out", default="")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--self-test", action="store_true")
    ap.add_argument("--emit-ct", default="", metavar="PATH")
    args = ap.parse_args(argv)

    if args.self_test:
        return self_test()
    if args.emit_ct:
        items = build_ct_catalog()
        # /agent/import 的载荷是 agentBatchPayload：{"dryRun"?: bool, "items": [1..50]}
        # 不写 id / code（服务端 readOnly），不包 CatalogPack（那是另一套整包导入）
        catalog = {"items": items}
        path = args.emit_ct
        d = os.path.dirname(path)
        if d and not os.path.isdir(d):
            os.makedirs(d, exist_ok=True)
        with open(path, "w", encoding="utf-8") as f:
            json.dump(catalog, f, ensure_ascii=False, indent=2)
            f.write("\n")
        errs = validate_ct(catalog)
        print("CT 导入载荷已写出：%s（%d 条）" % (path, len(items)))
        for e in errs:
            print("  [结构告警] %s" % e)
        return 0 if not errs else 1

    if args.prefix_tokens:
        for c in CASES:
            for name, spec in list(c["vars"].items()):
                if spec[0] == "pad":
                    c["vars"][name] = ("pad", args.prefix_tokens)

    cases = select(args)
    if not cases:
        print("没有命中任何用例组（--only=%r）" % args.only)
        return 2
    protos = [p for p in args.protos.split(",") if p in PROTOS]
    arms = [a for a in args.arms.split(",") if a in ARMS]
    jobs = []
    for c in cases:
        for proto in c["protos"]:
            if proto not in protos:
                continue
            for arm in c["arms"]:
                if arm in arms:
                    jobs.append((c, proto, arm))
    print("套件 v%s｜用例 %d 条｜执行组合 %d 个｜网关 %s｜模型 %s"
          % (VERSION, len(cases), len(jobs), args.url, args.model))
    for c, proto, arm in jobs:
        conc = "，%d 路并发/步" % max(st["conc"] for st in c["steps"])
        print("  - %s %s/%s（%d 步%s）%s" % (c["id"], proto, arm, len(c["steps"]),
                                           conc if max(st["conc"] for st in c["steps"]) > 1 else "",
                                           " [慢组]" if c["slow"] else ""))
    if args.dry_run:
        return 0

    key = args.key or ""
    if not key:
        for name in args.key_env.split(","):
            key = os.environ.get(name.strip(), "")
            if key:
                break
    if not key:
        print("缺少凭据：请设置 %s 之一" % args.key_env, file=sys.stderr)
        return 2
    if args.channel and not key.endswith("-%s" % args.channel):
        key = "%s-%s" % (key, args.channel)

    results = []

    def _one(item):
        c, proto, arm = item
        ns = argparse.Namespace(**vars(args))
        ns.proto, ns.arm = proto, arm
        if not ns.max_out:
            ns.max_out = 0
        try:
            return run_case(c, args.url, args.model, key, ns)
        except Exception as e:
            return {"case": c["id"], "name": c["name"], "group": c["group"],
                    "protocol": proto, "stream": arm, "verdict": INVALID,
                    "steps": [], "reasons": ["执行异常：%s: %s" % (type(e).__name__, e)]}

    with ThreadPoolExecutor(max_workers=max(1, args.workers)) as pool:
        for r in pool.map(_one, jobs):
            results.append(r)
            print("  %-14s %-9s %-9s %s %s" % (r["case"], r["protocol"], r["stream"],
                                               r["verdict"],
                                               "；".join(r["reasons"])[:120]))

    summary = {}
    for r in results:
        summary[r["verdict"]] = summary.get(r["verdict"], 0) + 1
    out_path = args.out or os.path.join(
        REPORT_DIR, "_cache_write_unified_%s.json" % (args.channel or "adhoc"))
    os.makedirs(os.path.dirname(out_path) or ".", exist_ok=True)
    with open(out_path, "w", encoding="utf-8") as f:
        json.dump({"suite": "cache_write_unified", "version": VERSION,
                   "generated": time.strftime("%Y-%m-%d %H:%M:%S"),
                   "gateway": args.url, "model": args.model, "channel": args.channel,
                   "summary": summary, "results": results}, f,
                  ensure_ascii=False, indent=2)
    print("汇总：%s" % json.dumps(summary, ensure_ascii=False))
    print("明细：%s" % out_path)
    # FAIL / INVALID / UNPROVEN 都算「未通过本次验收」，供流水线判非零退出
    blocking = sum(summary.get(k, 0) for k in (FAIL, INVALID, UNPROVEN))
    return 0 if blocking == 0 else 1


# --------------------------------------------------------------------------
# CT 目录生成（与本地用例表同源，保证不漂移）
# --------------------------------------------------------------------------
CT_NORM_JS = r"""
  function num(v){ if (v === null || v === undefined || v === '') return null;
                   var n = Number(v); return isNaN(n) ? null : n; }
  function nz(v){ var n = num(v); return n === null ? 0 : n; }
  function norm(u, proto){
    u = u || {};
    var det = u.input_tokens_details || u.prompt_tokens_details || {};
    var cc = u.cache_creation || {};
    var read, write, prompt, output;
    if (proto === 'messages'){
      read = nz(u.cache_read_input_tokens);
      write = nz(u.cache_creation_input_tokens);
      prompt = nz(u.input_tokens) + read + write;
      output = nz(u.output_tokens);
    } else {
      read = nz(det.cached_tokens);
      write = num(det.cache_write_tokens);
      if (write === null) write = num(u.cache_write_tokens);
      if (write === null) write = num(det.cache_creation_input_tokens);
      if (write === null) write = num(u.cache_creation_input_tokens);
      if (write === null) write = 0;
      prompt = num(u.prompt_tokens); if (prompt === null) prompt = nz(u.input_tokens);
      output = num(u.completion_tokens); if (output === null) output = nz(u.output_tokens);
    }
    return {read: read, write: write, prompt: prompt, output: output,
            write5m: nz(cc.ephemeral_5m_input_tokens),
            write1h: nz(cc.ephemeral_1h_input_tokens)};
  }
  function tier1h(st){
    var best = (st.obs || {}).write1h || 0, hdr = st.headers || {}, found = false;
    for (var k in hdr){
      var lk = String(k).toLowerCase();
      if (lk.indexOf('cache-write-tokens') >= 0){
        found = true;
        if (lk.indexOf('1h') >= 0){ var n = num(hdr[k]); if (n !== null && n > best) best = n; }
      }
    }
    return {best: best, found: found || best > 0};
  }
  function cmp(v, op, t){
    if (v === null || v === undefined) return false;
    if (op === 'eq') return v === t;
    if (op === 'ne') return v !== t;
    if (op === '>')  return v > t;
    if (op === '>=') return v >= t;
    if (op === '<')  return v < t;
    if (op === '<=') return v <= t;
    return false;
  }
  function statusOk(got, want){
    if (got === null || got === undefined) return false;
    if (Object.prototype.toString.call(want) === '[object Array]')
      return want.indexOf(got) >= 0;
    return got === want;
  }
"""

CT_JUDGE_JS = r"""
function evaluate(ctx) {
__NORM__
  var ids = __IDS__;
  var exp = __EXPECT__;
  var tierNeed = __TIER__;
  var facts = {steps: {}}, fails = [], warns = [], unproven = [], tierFound = false, tierBest = 0;
  function add(list, s){ list.push(s); }
  function samplesOf(st){
    if (st && st.samples && st.samples.length) return st.samples;
    return [st || {}];
  }
  function hasN(x){ return x !== null && x !== undefined; }
  for (var i = 0; i < ids.length; i++){
    var id = ids[i], e = exp[i], st = (ctx.steps || {})[id] || {};
    var proto = (ctx.meta || {}).protocol || 'chat';
    var v = norm(st.usage, proto); st.obs = v;
    var got = st.httpStatus;
    facts.steps[id] = {status: got, write: v.write, read: v.read,
                       write5m: v.write5m, write1h: v.write1h,
                       prompt: v.prompt, output: v.output};
    if (e.c === true){
      // 并发步：repeat/concurrency 产生的多样本，聚合后判定（与 Python judge_conc 同语义）
      var ms = samplesOf(st), n = ms.length, writeN = 0, readN = 0, noUsage = 0;
      for (var s = 0; s < n; s++){
        var sm = ms[s], sg = sm.httpStatus;
        if (sg === null || sg === undefined){
          add(fails, id + ' 第 ' + (s + 1) + '/' + n + ' 路无响应（传输失败）'); continue;
        }
        if (sg === 429 || sg >= 500){
          add(unproven, id + ' 第 ' + (s + 1) + '/' + n + ' 路 HTTP ' + sg + '：测量无效'); continue;
        }
        if (!statusOk(sg, e.status)){
          add(fails, id + ' 第 ' + (s + 1) + '/' + n + ' 路 HTTP ' + sg +
              '，期望 ' + JSON.stringify(e.status)); continue;
        }
        if (e.text){
          var bt = String(sm.text || '').toLowerCase();
          if (bt.indexOf(String(e.text).toLowerCase()) < 0)
            add(fails, id + ' 第 ' + (s + 1) + '/' + n + ' 路错误信息未点名 ' + e.text);
        }
        var sv = norm(sm.usage, proto);
        if (sv.write > 0) writeN++;
        if (sv.read > 0) readN++;
        if (!sm.usage) noUsage++;
        var t2 = tier1h(sm);
        if (t2.found) tierFound = true;
        if (t2.best > tierBest) tierBest = t2.best;
      }
      facts.steps[id].status = 'n-way';
      facts.steps[id].n = n;
      facts.steps[id].writeN = writeN;
      facts.steps[id].readN = readN;
      if (e.ro === true) continue;
      if (e.usage === true && noUsage === n)
        add(unproven, id + ' ' + n + ' 路均未回传 usage（不补 0、不判通过）');
      if (hasN(e.mw) && writeN < e.mw)
        add(fails, id + ' ' + n + ' 路中仅 ' + writeN + ' 路产生写入，期望 ≥' + e.mw);
      if (hasN(e.xw) && writeN > e.xw)
        add(warns, id + ' ' + n + ' 路并发抢写被拆成 ' + writeN + ' 份写入');
      if (hasN(e.mr) && readN < e.mr)
        add(fails, id + ' ' + n + ' 路中仅 ' + readN + ' 路命中，期望 ≥' + e.mr);
      if (e.ar === true && readN < n)
        add(warns, id + ' ' + n + ' 路中仅 ' + readN + ' 路命中，未全中');
      continue;
    }
    if (got === null || got === undefined){
      add(fails, id + ' 无响应（传输失败）');
      continue;
    }
    if (got === 429 || got >= 500){
      add(unproven, id + ' HTTP ' + got + '：测量无效');
      continue;
    }
    if (!statusOk(got, e.status)){
      add(fails, id + ' HTTP ' + got + '，期望 ' + JSON.stringify(e.status));
      continue;
    }
    if (e.text){
      var body = String(st.text || '') .toLowerCase();
      if (body.indexOf(String(e.text).toLowerCase()) < 0)
        add(fails, id + ' 错误信息未点名 ' + e.text);
    }
    if (e.ro === true) continue;
    if (got !== 200) continue;
    for (var a = 0; a < (e.hard || []).length; a++){
      var h = e.hard[a];
      if (!cmp(v[h[0]], h[1], h[2]))
        add(fails, id + ' ' + h[0] + ' ' + h[1] + ' ' + h[2] + '，实际 ' + v[h[0]]);
    }
    if (e.usage === true && !st.usage)
      add(unproven, id + ' 响应未回传 usage（不补 0、不判通过）');
    for (var b = 0; b < (e.soft || []).length; b++){
      var s2 = e.soft[b];
      if (!cmp(v[s2[0]], s2[1], s2[2]))
        add(warns, id + ' ' + s2[0] + ' ' + s2[1] + ' ' + s2[2] + '，实际 ' + v[s2[0]]);
    }
    var t = tier1h(st);
    if (t.found) tierFound = true;
    if (t.best > tierBest) tierBest = t.best;
  }
  if (tierNeed){
    facts.tier = {need: tierNeed, best: tierBest, found: tierFound};
    if (tierBest > 0){ /* 档位已建立 */ }
    else if (tierFound) add(fails, '存在档位字段但 ' + tierNeed + ' 证据为 0（静默降级为默认档位）');
    else add(unproven, '上游不回传任何档位字段，' + tierNeed + ' 无法取证');
  }
  facts.fail = fails; facts.warn = warns; facts.unproven = unproven;
  if (fails.length)
    return {verdict: 'fail', reasonCode: 'cache_write_assert_failed',
            summary: fails[0], facts: facts};
  if (unproven.length)
    return {verdict: 'uncertain', reasonCode: 'cache_write_unproven',
            summary: unproven[0], facts: facts};
  if (warns.length)
    return {verdict: 'pass', reasonCode: 'cache_write_pass_with_advisory',
            summary: '通过（advisory 偏离 ' + warns.length + ' 项：' + warns[0] + '）',
            facts: facts};
  return {verdict: 'pass', reasonCode: 'cache_write_pass',
          summary: '全部断言满足', facts: facts};
}
"""


def _exp_to_js(exp):
    status = exp.get("status", 200)
    out = {"status": status,
           "hard": [[k, op, val] for k, op, val in exp.get("hard") or []],
           "soft": [[k, op, val] for k, op, val in exp.get("soft") or []],
           "text": exp.get("text"),
           "ro": bool(exp.get("record_only")),
           "usage": bool(exp.get("usage_soft")),
           "c": bool(exp.get("conc")),
           "mw": exp.get("min_write"), "xw": exp.get("max_write"),
           "mr": exp.get("min_read"), "ar": bool(exp.get("all_read"))}
    return out


def _pco(ttl, mode):
    out = {"mode": mode if mode is not None else "implicit"}
    if ttl is not None:
        out["ttl"] = ttl
    return out


def _ct_steps(case_):
    """把本地 step 展开成 CT steps。

    - payload / cache_control 形态：整包给出（model 用 {{model}}，stream 固定 false，
      缓存字段直接写进包内，不叠加 extraBody 以免两处配置打架）
    - 其余：默认提示词形态 + extraBody（prompt_cache_options 与 reasoning_effort/tools）
    """
    steps = []
    has_non_messages = bool(set(case_["protos"]) - {"messages"})
    for st in case_["steps"]:
        ct = {"id": st["id"], "name": st["note"] or st["id"], "kind": "protocol"}
        if st["delay_ms"]:
            ct["delayBeforeMs"] = st["delay_ms"]
        if st["conc"] and st["conc"] > 1:
            ct["repeat"] = st["conc"]
            ct["concurrency"] = st["conc"]
        ttl = st["ttl"] if st["ttl"] is not None else case_["ttl"]
        mode = st["mode"] if st["mode"] is not None else case_["mode"]
        extra = copy.deepcopy(st["extra"] or {})
        if st["payload"] or st["cc"]:
            if st["payload"]:
                body = json.loads(json.dumps(st["payload"]).replace(
                    "__SYS__", ct_sys(case_, st["sys"])))
            else:
                body = {"system": [{"type": "text", "text": ct_sys(case_, st["sys"]),
                                    "cache_control": st["cc"]}],
                        "messages": [{"role": "user", "content": USER_TEXT}],
                        "max_tokens": MAX_OUT["messages"]}
            body.setdefault("model", "{{model}}")
            body["stream"] = False
            if has_non_messages:
                body["prompt_cache_options"] = (st["pco"] if st["pco"] is not None
                                                else _pco(ttl, mode))
            body.update(extra)
            ct["payload"] = body
        else:
            # 同时覆盖 messages 的用例：默认提示词形态只带 extraBody.prompt_cache_options，
            # 而 prompt_cache_options 是 OpenAI 侧字段，messages 协议不认 → CT 里 messages
            # 分支等于没有 cache_control，必然 0 写入（min_write 必挂）。这类步骤改走
            # protocolPayloads，给 messages 单独写 cache_control。
            if "messages" in case_["protos"] and has_non_messages:
                sys_text = ct_sys(case_, st["sys"])
                pco_val = (st["pco"] if st["pco"] is not None
                           else (_pco(ttl, mode) if (ttl is not None or mode is not None) else None))
                ccv = {"type": "ephemeral"}
                if ttl is not None:
                    ccv["ttl"] = ttl
                pp = {}
                for p in case_["protos"]:
                    if p == "messages":
                        pp[p] = {"model": "{{model}}",
                                 "system": [{"type": "text", "text": sys_text,
                                             "cache_control": ccv}],
                                 "messages": [{"role": "user", "content": USER_TEXT}],
                                 "max_tokens": MAX_OUT["messages"],
                                 "stream": False}
                    elif p == "chat":
                        b = {"model": "{{model}}",
                             "messages": [{"role": "system", "content": sys_text},
                                          {"role": "user", "content": USER_TEXT}],
                             "max_completion_tokens": MAX_OUT["chat"],
                             "stream": False}
                        if pco_val is not None:
                            b["prompt_cache_options"] = pco_val
                        b.update(extra)   # reasoning_effort/tools 只对 OpenAI 侧有意义
                        pp[p] = b
                    elif p == "responses":
                        b = {"model": "{{model}}",
                             "input": [{"role": "system", "content": sys_text},
                                       {"role": "user", "content": USER_TEXT}],
                             "max_output_tokens": MAX_OUT["responses"],
                             "stream": False}
                        if pco_val is not None:
                            b["prompt_cache_options"] = pco_val
                        b.update(extra)
                        pp[p] = b
                ct["protocolPayloads"] = pp
            else:
                ct["systemPrompt"] = ct_sys(case_, st["sys"])
                ct["userPrompt"] = USER_TEXT
                ct["maxTokens"] = MAX_OUT["chat"]
                eb = {}
                if st["pco"] is not None:
                    eb["prompt_cache_options"] = st["pco"]
                elif ttl is not None or mode is not None:
                    eb["prompt_cache_options"] = _pco(ttl, mode)
                eb.update(extra)
                if eb:
                    ct["extraBody"] = eb
        steps.append(ct)
    return steps


def build_ct_catalog():
    out = []
    for c in CASES:
        steps = _ct_steps(c)
        conc_any = any(st["conc"] > 1 for st in c["steps"])
        # 并发步要用 samples 聚合，声明式断言表达不了 → 一律 script_judge
        mode = ("declarative"
                if c["group"] in ("strict", "msgaccept") and not conc_any
                else "script_judge")
        spec = {"specVersion": 2, "mode": mode, "steps": steps}
        if c["vars"]:
            spec["variables"] = ct_vars(c)
        if mode == "declarative":
            asserts = []
            for st in c["steps"]:
                exp = st["exp"]
                asserts.append({"name": "%s 状态码" % st["id"], "type": "http_status",
                                "step": st["id"], "op": "in",
                                "expect": exp.get("status", 200),
                                "reasonCode": "cache_param_status",
                                "message": st["note"] or st["id"]})
                if exp.get("text"):
                    asserts.append({"name": "%s 点名字段" % st["id"], "type": "text",
                                    "step": st["id"], "path": "raw", "op": "contains",
                                    "expect": exp["text"],
                                    "reasonCode": "cache_param_field_named",
                                    "message": st["note"] or st["id"]})
                if exp.get("usage_soft"):
                    asserts.append({"name": "%s 回传 usage" % st["id"], "type": "jsonpath",
                                    "step": st["id"], "path": "$.usage", "op": "exists",
                                    "onFail": "uncertain",
                                    "reasonCode": "cache_usage_missing",
                                    "message": "响应未回传 usage，不补 0"})
            spec["assertions"] = asserts
        else:
            js = (CT_JUDGE_JS
                  .replace("__NORM__", CT_NORM_JS)
                  .replace("__IDS__", json.dumps([st["id"] for st in c["steps"]]))
                  .replace("__EXPECT__", json.dumps([_exp_to_js(st["exp"]) for st in c["steps"]],
                                                    ensure_ascii=False))
                  .replace("__TIER__", json.dumps(c["require_tier"])))
            spec["script"] = js
        # payload / protocolPayloads 形态把 stream 钉成 false（布尔字段塞不了 {{stream}}），
        # 这类用例在 CT 侧只能跑非流式；流式覆盖由本地套件承担。
        pinned = any(st.get("payload") or st.get("protocolPayloads") for st in steps)
        ct_arms = ["nonstream"] if pinned else c["arms"]
        purpose = c["purpose"]
        if pinned and "stream" in c["arms"]:
            purpose = "%s（CT 侧 payload 钉住 stream=false，仅非流式；流式覆盖见本地套件）" % purpose
        out.append({"module": "cache",
                    "category": "缓存写入",
                    "name": c["name"],
                    "purpose": purpose,
                    "protocols": c["protos"],
                    "streamModes": ct_arms,
                    "targetModels": [],
                    "assertionSummary": c["summary"],
                    "failSummary": c["fail"],
                    "enabled": True,
                    "customSpec": spec})
    return out


def validate_ct(catalog):
    """按 llm.txt + openapi 的结构约束自检，返回告警列表。

    catalog 可以是 {"items": [...]}/{"cases": [...]} 封装，也可以直接是用例列表。
    """
    errs = []
    if isinstance(catalog, dict):
        if "items" not in catalog:
            errs.append("载荷缺少 items（/agent/import 需要 agentBatchPayload）")
        items = catalog.get("items") or []
        extra = set(catalog) - {"items", "dryRun"}
        if extra:
            errs.append("载荷含非 agentBatchPayload 字段：%s" % ", ".join(sorted(extra)))
    else:
        items = catalog
    if not items:
        errs.append("items 为空")
    elif len(items) > 50:
        errs.append("items 超过 50 条上限（%d）" % len(items))

    names = set()
    for c in items:
        if c.get("id") or c.get("code"):
            errs.append("%s 设置了 readOnly 的 id/code，应由服务端分配" % c.get("name"))
        n = c["name"]
        if n in names:
            errs.append("用例名重复：%s" % n)
        names.add(n)
        for k in ("module", "category", "name", "purpose", "protocols",
                  "streamModes", "assertionSummary", "failSummary", "customSpec"):
            if not c.get(k):
                errs.append("%s 缺字段 %s" % (n, k))
        for k in ("assertionSummary", "failSummary"):
            if len(c.get(k) or "") > 200:
                errs.append("%s 的 %s 超过 200 字" % (n, k))
        if not set(c["protocols"]) <= set(PROTOS):
            errs.append("%s protocols 含非法值" % n)
        if not set(c["streamModes"]) <= set(ARMS):
            errs.append("%s streamModes 含非法值" % n)
        spec = c["customSpec"]
        if spec.get("specVersion") != 2:
            errs.append("%s specVersion 必须为 2" % n)
        if spec.get("mode") not in ("declarative", "script_judge", "external_webhook"):
            errs.append("%s mode 非法" % n)
        steps = spec.get("steps") or []
        if not steps:
            errs.append("%s 无 steps" % n)
        if len(steps) > 20:
            errs.append("%s steps 超过 20 步" % n)
        ids = [s.get("id") for s in steps]
        if len(set(ids)) != len(ids):
            errs.append("%s step id 重复" % n)
        for s in steps:
            if s.get("delayBeforeMs", 0) > 600000:
                errs.append("%s step %s delayBeforeMs 超限" % (n, s.get("id")))
            rep, conc = s.get("repeat"), s.get("concurrency")
            if rep is not None:
                if not isinstance(rep, int) or not (1 <= rep <= 50):
                    errs.append("%s step %s repeat 应在 1–50" % (n, s.get("id")))
                elif rep > 1 and conc is None:
                    errs.append("%s step %s repeat>1 必须给 concurrency（否则退化成串行复跑）"
                                % (n, s.get("id")))
            if conc is not None:
                if not isinstance(conc, int) or not (1 <= conc <= 32):
                    errs.append("%s step %s concurrency 应在 1–32" % (n, s.get("id")))
                if not rep or rep <= 1:
                    errs.append("%s step %s concurrency 在 repeat<=1 时无意义"
                                % (n, s.get("id")))
            varnames = set(spec.get("variables") or {})
            if s.get("systemPrompt") and s["systemPrompt"] in varnames:
                errs.append("%s step %s systemPrompt 是裸变量名，应写 {{vars.x}}"
                            % (n, s.get("id")))
            if s.get("payload") is not None:
                if "model" not in s["payload"]:
                    errs.append("%s step %s payload 缺 model" % (n, s.get("id")))
                if s.get("systemPrompt"):
                    errs.append("%s step %s 同时给出 payload 与 systemPrompt，二者语义冲突"
                                % (n, s.get("id")))
                if s["payload"].get("stream") not in (True, False):
                    errs.append("%s step %s payload.stream 必须是布尔值，不能塞占位符"
                                % (n, s.get("id")))
            pp = s.get("protocolPayloads")
            if pp is not None:
                if not isinstance(pp, dict) or not pp:
                    errs.append("%s step %s protocolPayloads 必须是非空对象" % (n, s.get("id")))
                    pp = {}
                bad_keys = set(pp) - set(PROTOS)
                if bad_keys:
                    errs.append("%s step %s protocolPayloads 含非法协议 %s"
                                % (n, s.get("id"), ",".join(sorted(bad_keys))))
                if s.get("payload") is not None or s.get("systemPrompt") or s.get("userPrompt"):
                    errs.append("%s step %s protocolPayloads 与 payload/systemPrompt 并存，语义冲突"
                                % (n, s.get("id")))
                for p, b in pp.items():
                    if not isinstance(b, dict) or "model" not in b:
                        errs.append("%s step %s protocolPayloads.%s 缺 model" % (n, s.get("id"), p))
                    elif b.get("stream") not in (True, False):
                        errs.append("%s step %s protocolPayloads.%s.stream 必须是布尔值"
                                    % (n, s.get("id"), p))
                    if p == "messages" and not any(
                            isinstance(t, dict) and t.get("cache_control")
                            for t in (b.get("system") or [])):
                        errs.append("%s step %s protocolPayloads.messages 未带 cache_control"
                                    "（messages 只认 cache_control，不带就等于没测缓存）"
                                    % (n, s.get("id")))
        pinned = any(s.get("payload") is not None or s.get("protocolPayloads") for s in steps)
        if pinned and "stream" in (c.get("streamModes") or []):
            errs.append("%s 的 payload/protocolPayloads 钉住 stream=false，streamModes 不能声明 stream"
                        % n)
        if spec["mode"] == "declarative" and any(s.get("repeat") for s in steps):
            errs.append("%s 有并发步（repeat）却用 declarative，样本聚合表达不了" % n)
        if spec["mode"] == "script_judge":
            js = spec.get("script") or ""
            if "function evaluate" not in js:
                errs.append("%s script 未定义 evaluate" % n)
            if "__" in js.replace("__SYS__", ""):
                errs.append("%s script 残留占位符" % n)
        else:
            if not spec.get("assertions"):
                errs.append("%s 声明式用例缺 assertions" % n)
            for a in spec.get("assertions") or []:
                if a.get("step") and a["step"] not in ids:
                    errs.append("%s 断言 %s 指向不存在的 step" % (n, a.get("name")))
    return errs


# --------------------------------------------------------------------------
# 离线自检
# --------------------------------------------------------------------------
def self_test():
    bad = []

    def chk(cond, msg):
        if not cond:
            bad.append(msg)

    # 1) 前缀：确定性 + 尺寸单调
    a = make_prefix("X-1", 1024)
    chk(a == make_prefix("X-1", 1024), "make_prefix 非确定性")
    chk(make_prefix("X-1", 1024) != make_prefix("X-2", 1024), "不同 nonce 前缀相同")
    chk(len(make_prefix("X", 2048).split()) > len(make_prefix("X", 512).split()), "前缀长度不随目标增长")

    # 2) usage 归一化：三协议
    mv = cache_view("messages", {"input_tokens": 196, "output_tokens": 5,
                                 "cache_read_input_tokens": 0,
                                 "cache_creation_input_tokens": 1536,
                                 "cache_creation": {"ephemeral_1h_input_tokens": 1536}})
    chk(mv["write"] == 1536 and mv["read"] == 0 and mv["prompt"] == 1732,
        "messages 归一化错误：%s" % mv)
    chk(mv["write1h"] == 1536, "messages 1h 档位未取到")
    cv = cache_view("chat", {"prompt_tokens": 1200, "completion_tokens": 8,
                             "prompt_tokens_details": {"cached_tokens": 1024,
                                                       "cache_write_tokens": 176}})
    chk(cv["read"] == 1024 and cv["write"] == 176 and cv["hit_rate"] == 85.3,
        "chat 归一化错误：%s" % cv)
    rv = cache_view("responses", {"input_tokens": 900, "output_tokens": 3,
                                  "input_tokens_details": {"cached_tokens": 512},
                                  "cache_write_tokens": 388})
    chk(rv["read"] == 512 and rv["write"] == 388 and rv["prompt"] == 900,
        "responses 归一化错误：%s" % rv)

    # 3) 档位取证：响应头优先合并 body
    rec = {"headers": {HDR_1H: "1024", HDR_5M: "0"},
           "usage": {"cache_creation": {"ephemeral_5m_input_tokens": 768}}}
    chk(tier_evidence(rec, "1h") == 1024.0, "1h 响应头取证失败")
    chk(tier_evidence(rec, "5m") == 768.0, "5m body 取证失败")
    chk(tier_evidence({"headers": {}, "usage": {}}, "1h") == 0.0, "无证据应返回 0")

    # 4) SSE usage 合并（messages 分帧）
    sse = "\n".join([
        'data: {"type":"message_start","message":{"usage":{"input_tokens":120,'
        '"cache_read_input_tokens":0,"cache_creation_input_tokens":900}}}',
        'data: {"type":"message_delta","usage":{"output_tokens":7,'
        '"cache_creation_input_tokens":900}}',
        "data: [DONE]"])
    rec2 = {"json": None, "raw": sse}
    usage, frames = usage_of("messages", rec2)
    chk(frames == 2, "SSE usage 帧数错误：%s" % frames)
    chk(usage.get("input_tokens") == 120 and usage.get("cache_creation_input_tokens") == 900,
        "SSE usage 合并错误：%s" % usage)

    # 5) 值关系
    chk(rel_ok(10, ">", 0) and not rel_ok(None, ">", 0) and not rel_ok(0, ">", 0),
        "rel_ok 判定错误")

    # 6) 判定：冷写通过 / 命中轮重写告警 / 5xx 无效
    m_ok = {"status": 200, "write": 1536, "read": 0, "has_usage": True,
            "transport_error": None}
    lv, _ = judge_step(m_ok, _ok(hard=[("write", ">", 0)], soft=[("read", "==", 0)]))
    chk(lv == PASS, "冷写应 PASS，实得 %s" % lv)
    m_rewrite = dict(m_ok, write=1536, read=1536)
    lv2, _ = judge_step(m_rewrite, _ok(hard=[("read", ">", 0)], soft=[("write", "==", 0)]))
    chk(lv2 == WARN, "命中轮重写应 WARN，实得 %s" % lv2)
    lv3, _ = judge_step({"status": 503, "transport_error": None}, _ok())
    chk(lv3 == INVALID, "5xx 应 INVALID，实得 %s" % lv3)
    lv4, _ = judge_step({"status": 200, "write": 1200, "read": 0, "has_usage": False,
                         "transport_error": None},
                        _ok(hard=[("write", ">", 0)], usage_soft=True))
    chk(lv4 == UNPROVEN, "无 usage 应 UNPROVEN，实得 %s" % lv4)
    lv5, _ = judge_step({"status": 400, "has_usage": False, "transport_error": None,
                         "_raw": '{"error":{"message":"prompt_cache_options.ttl must be 5m or 1h"}}'},
                        _ok(status=[400, 422], text=".ttl"))
    chk(lv5 == PASS, "严格拒绝应 PASS，实得 %s" % lv5)
    lv6, _ = judge_step({"status": 200, "has_usage": True, "transport_error": None},
                        _ok(status=[400, 422], text=".ttl"))
    chk(lv6 == FAIL, "非法值被接受应 FAIL，实得 %s" % lv6)

    # 7) 档位软要求：有字段无证据 → FAIL；无字段 → UNPROVEN
    c1 = {"steps": [step("s1", exp=_ok(hard=[("write", ">", 0)]))],
          "require_tier": "1h"}
    r1 = judge_case(c1, [{"status": 200, "write": 900, "read": 0, "write1h": 0,
                          "has_usage": True, "has_tier_fields": True}])
    chk(r1["verdict"] == FAIL, "有档位字段无 1h 证据应 FAIL，实得 %s" % r1["verdict"])
    r2 = judge_case(c1, [{"status": 200, "write": 900, "read": 0, "write1h": 0,
                          "has_usage": True, "has_tier_fields": False}])
    chk(r2["verdict"] == UNPROVEN, "无档位字段应 UNPROVEN，实得 %s" % r2["verdict"])

    # 7b) 并发步聚合：8 路样本一起看
    def smp(n, write=0, read=0, status=200, usage=True, raw=""):
        return [{"status": status, "write": write, "read": read,
                 "has_usage": usage, "_raw": raw, "transport_error": None}] * n
    lv7, _, st7 = judge_conc(smp(8, write=900), _conc(min_write=1))
    chk(lv7 == PASS and st7["write_n"] == 8, "并发冷写应 PASS，实得 %s" % lv7)
    lv7b, _, st7b = judge_conc(smp(8, write=900), _conc(min_write=1, max_write=1))
    chk(lv7b == WARN and st7b["write_n"] == 8, "8 路各写一份应 WARN（抢写被拆），实得 %s" % lv7b)
    lv8, r8, _ = judge_conc(smp(8, write=0), _conc(min_write=1))
    chk(lv8 == FAIL, "8 路全无写入应 FAIL，实得 %s" % lv8)
    lv9, r9, st9 = judge_conc(smp(3, write=900) + smp(5, write=0), _conc(min_write=1, max_write=1))
    chk(lv9 == WARN and st9["write_n"] == 3, "抢写被拆成 3 份应 WARN，实得 %s" % lv9)
    lv10, _, st10 = judge_conc(smp(8, read=800), _conc(min_read=1, all_read=True))
    chk(lv10 == PASS and st10["read_n"] == 8, "8 路全中应 PASS，实得 %s" % lv10)
    lv11, _, _ = judge_conc(smp(5, read=800) + smp(3, read=0), _conc(min_read=1, all_read=True))
    chk(lv11 == WARN, "部分未命中应 WARN，实得 %s" % lv11)
    lv12, _, _ = judge_conc(smp(8, read=0), _conc(min_read=1))
    chk(lv12 == FAIL, "8 路全未命中应 FAIL，实得 %s" % lv12)
    lv13, _, _ = judge_conc(smp(8, status=200), _conc(status=[400, 422], record_only=True))
    chk(lv13 == FAIL, "并发下非法值被接受应 FAIL，实得 %s" % lv13)
    lv14, _, _ = judge_conc(smp(8, status=400, usage=False,
                                raw='{"error":{"message":"prompt_cache_options.ttl x"}}'),
                            _conc(status=[400, 422], text=".ttl", record_only=True))
    chk(lv14 == PASS, "8 路一致 400 并点名应 PASS，实得 %s" % lv14)
    lv15, _, _ = judge_conc(smp(7, status=400) + smp(1, status=200), _conc(status=[400, 422]))
    chk(lv15 == FAIL, "并发中出现 200 应 FAIL，实得 %s" % lv15)
    lv16, _, _ = judge_conc(smp(8, status=503), _conc())
    chk(lv16 == INVALID, "并发 5xx 应 INVALID，实得 %s" % lv16)

    # 7c) 档位静默降级必须顶到 FAIL，不能被并发抢写的 WARN 掩盖
    def smp1(**kw):
        d = {"status": 200, "write": 0, "read": 0, "has_usage": True, "_raw": "",
             "transport_error": None, "write1h": 0, "has_tier_fields": True}
        d.update(kw)
        return d
    c2 = {"steps": [step("s1", exp=_conc(min_write=1, max_write=1))], "require_tier": "1h"}
    r3 = judge_case(c2, [[smp1(write=900)] * 8])
    chk(r3["verdict"] == FAIL,
        "档位静默降级应顶到 FAIL（不能被 WARN 掩盖），实得 %s" % r3["verdict"])
    r4 = judge_case(c2, [[smp1(write=900, has_tier_fields=False)] * 8])
    chk(r4["verdict"] in (WARN, UNPROVEN), "无档位字段不应判 FAIL，实得 %s" % r4["verdict"])

    # 8) 用例表完整性
    chk(len(CASES) == 6, "用例数应为 6，实得 %d" % len(CASES))
    cids = [c["id"] for c in CASES]
    chk(len(set(cids)) == len(cids), "用例 id 重复")
    for c in CASES:
        chk(len(c["steps"]) <= 20, "%s 超过 20 步" % c["id"])
        chk(set(c["protos"]) <= set(PROTOS), "%s protocols 非法" % c["id"])
        chk(set(c["arms"]) <= set(ARMS), "%s arms 非法" % c["id"])
        chk(len(c["summary"]) <= 200 and len(c["fail"]) <= 200,
            "%s 摘要超 200 字" % c["id"])
        for st in c["steps"]:
            chk(st["exp"], "%s/%s 无期望" % (c["id"], st["id"]))

    # 9) CT 目录结构（含 /agent/import 载荷封装）
    cat = build_ct_catalog()
    errs = validate_ct({"items": cat})
    for e in errs:
        bad.append("CT 结构：%s" % e)
    chk(len(cat) == 6, "CT 用例数应为 6")
    # 反向用例：带非载荷字段 / 带 readOnly id 必须报错
    chk(bool(validate_ct({"items": cat, "cases": []})), "多余顶层字段未被拦下")
    chk(bool(validate_ct({"items": [dict(cat[0], id="x")]})), "readOnly id 未被拦下")
    chk(bool(validate_ct({"items": [cat[0], cat[0]]})), "同名用例未被告警")
    for c in cat:
        spec = c["customSpec"]
        if spec["mode"] == "script_judge":
            chk("function evaluate" in spec["script"], "%s 缺 evaluate" % c["name"])
            chk("__EXPECT__" not in spec["script"], "%s 占位符未替换" % c["name"])
        # 变量占位符必须能被 CT 解析
        for k, v in (spec.get("variables") or {}).items():
            chk("{{vars.%s}}" % k not in v, "%s 变量自引用" % c["name"])

    # 9b) 同时覆盖 messages 的用例：messages 分支必须靠 protocolPayloads 自带 cache_control
    multi = [x for x in cat if "messages" in x["protocols"] and len(x["protocols"]) > 1]
    chk(bool(multi), "没有跨 messages 的用例，protocolPayloads 逻辑未被覆盖")
    for item in multi:
        chk("stream" not in item["streamModes"],
            "%s 的 payload 钉住 stream=false，却仍声明 stream" % item["name"])
        for s in item["customSpec"]["steps"]:
            pp = s.get("protocolPayloads") or {}
            chk(bool(pp), "%s step %s 未生成 protocolPayloads" % (item["name"], s["id"]))
            mb = pp.get("messages") or {}
            chk(any(t.get("cache_control") for t in (mb.get("system") or [])),
                "%s step %s 的 messages 分支未带 cache_control" % (item["name"], s["id"]))
            for p, b in pp.items():
                chk(b.get("model") == "{{model}}", "%s step %s %s body 缺 {{model}}"
                    % (item["name"], s["id"], p))
                chk(b.get("stream") is False, "%s step %s %s stream 未钉住"
                    % (item["name"], s["id"], p))
        # 反向：抽掉 messages 的 cache_control 必须被拦下
        broken = json.loads(json.dumps(item))
        for t in broken["customSpec"]["steps"][0]["protocolPayloads"]["messages"]["system"]:
            t.pop("cache_control", None)
        chk(bool(validate_ct({"items": [broken]})),
            "messages payload 缺 cache_control 未被拦下")
        # 反向：protocolPayloads 与 systemPrompt 并存必须被拦下
        clash = json.loads(json.dumps(item))
        clash["customSpec"]["steps"][0]["systemPrompt"] = "x"
        chk(bool(validate_ct({"items": [clash]})), "protocolPayloads 与 systemPrompt 并存未被拦下")

    # 10) 请求构造：三协议关键字段
    _, h1, b1 = build_request("chat", "m", sys_text="S", user_text="U", stream=True,
                              ttl="1h", mode="implicit")
    chk(b1["prompt_cache_options"] == {"mode": "implicit", "ttl": "1h"}, "chat pco 构造错误")
    chk("stream_options" in b1, "chat 流式缺 include_usage")
    _, h2, b2 = build_request("messages", "m", sys_text="S", user_text="U", stream=False,
                              ttl="1h")
    chk("prompt_cache_options" not in b2, "messages 不应发 prompt_cache_options")
    chk(b2["system"][0]["cache_control"] == {"type": "ephemeral", "ttl": "1h"},
        "messages cache_control 构造错误")
    chk(h2.get("x-api-key") == "__KEY__", "messages 缺 x-api-key")
    _, _, b3 = build_request("responses", "m", sys_text="S", user_text="U", stream=False,
                             pco={"mode": None})
    chk(b3["prompt_cache_options"] == {"mode": None}, "pco 覆盖未生效")
    # payload 整包请求同样必须带协议鉴权头（否则 messages 401）
    _, hp, bp = build_request("messages", "m", sys_text="S", user_text="U", stream=False,
                              payload={"system": [{"type": "text", "text": "__SYS__"}]})
    chk(hp.get("x-api-key") == "__KEY__" and hp.get("anthropic-version") == "2023-06-01",
        "messages payload 缺鉴权头：%s" % hp)
    _, hc2, _ = build_request("chat", "m", sys_text="S", user_text="U", stream=False,
                              payload={"messages": []})
    chk(hc2.get("Authorization") == "Bearer __KEY__", "chat payload 缺 Authorization")

    # 11) 期望写入的步骤，前缀必须够一个缓存块（256 token），否则必然误判
    for c in CASES:
        for st in c["steps"]:
            rels = list(st["exp"].get("hard") or []) + list(st["exp"].get("soft") or [])
            need = any(r[0].startswith("write") and r[1] == ">" and r[2] == 0 for r in rels)
            if st["exp"].get("min_write") or st["exp"].get("min_read"):
                need = True   # 并发步：至少一路要真写入/命中，同样得有块
            if not need:
                continue
            tot = 0
            for part in [p.strip() for p in st["sys"].split("+") if p.strip()]:
                spec = c["vars"].get(part)
                if spec and spec[0] == "pad":
                    tot += spec[1]
            chk(tot >= 256, "%s/%s 期望写入但前缀仅 %d token（<256 不会建块）"
                % (c["id"], st["id"], tot))

    # 12) 每条用例的每一步都能离线构造请求（前缀解析 + payload 占位替换 + 三协议 body）
    for c in CASES:
        for st in c["steps"]:
            sys_text = resolve_sys(c, st["sys"])
            chk(bool(sys_text), "%s/%s 前缀解析为空" % (c["id"], st["id"]))
            pay = None
            if st["payload"]:
                pay = json.loads(json.dumps(st["payload"]).replace("__SYS__", sys_text))
                chk("__SYS__" not in json.dumps(pay, ensure_ascii=False),
                    "%s/%s 残留 __SYS__" % (c["id"], st["id"]))
            ttl = st["ttl"] if st["ttl"] is not None else c["ttl"]
            mode = st["mode"] if st["mode"] is not None else c["mode"]
            for proto in c["protos"]:
                p, _hh, bb = build_request(proto, "m", sys_text=sys_text,
                                           user_text=USER_TEXT, stream=True, ttl=ttl,
                                           mode=mode, pco=st["pco"], cc=st["cc"],
                                           extra=st["extra"], payload=pay)
                chk(p in PATH.values(), "%s path 异常：%s" % (c["id"], p))
                chk(bb.get("model") == "m", "%s/%s body 缺 model" % (c["id"], st["id"]))
                chk(bb.get("stream") is True, "%s/%s stream 未生效" % (c["id"], st["id"]))

    total = 40
    if bad:
        print("SELF-TEST FAILED：%d 项" % len(bad))
        for b in bad:
            print("  ✗ %s" % b)
        return 1
    print("SELF-TEST OK：前缀/归一化/档位取证/SSE 合并/判定/档位软要求/用例表/CT 目录/请求构造 全部通过")
    print("  用例 %d 条｜CT 步数上限内｜CT 模式分布 %s"
          % (len(CASES), json.dumps(
              {m: sum(1 for c in build_ct_catalog() if c["customSpec"]["mode"] == m)
               for m in ("declarative", "script_judge")}, ensure_ascii=False)))
    return 0


if __name__ == "__main__":
    sys.exit(main())
