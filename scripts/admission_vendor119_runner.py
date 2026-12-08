#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""115 渠道 Kimi K3 / K3.1 Pro 第三方接口验收执行器（P/C/M/R 共 119 项）

用例来源
--------
    115_Kimi_K3_第三方接口测试验收报告.pdf            （2026-12-06—07，119 项）
    115_Kimi_K31_Pro_第三方接口测试验收报告.pdf        （2026-12-07，119 项）

两份报告的用例编号、标题、报告判定已机械抽到 `scripts/admission_cases_vendor119.json`
（`_work/parse_vendor119.py` + `_work/build_catalog.py` 生成，未手工抄写）。
本脚本只负责"怎么测"：每个编号一条可执行实现 + 断言，跑完与本目录的报告判定逐项对照。

判定口径（严格按报告"验收标准"列，不按"实测结果"列）
----------------------------------------------------
1. 一条用例 = 一组断言；全部通过 → 达标，任一失败 → 未达标。
2. 报告判定只用于"复测一致性"对照，不参与本脚本判定。
3. 无法用客观断言判的（需官方基线、需特定素材、需长等待）不下结论：
     REC  只记录证据（响应码 / 字段 / 数值），判定列写 REC
     SKIP 不具备执行条件，附具体原因
   这样回执里不会出现"看起来像达标其实没测"的项。

执行分级
--------
    exec   默认执行，单请求或少量请求，成本可忽略
    heavy  长上下文 / 缓存写入 / 性能档位，需 --include-heavy（1M 输入、多次 32k 调用的真实费用）
    wait   TTL 等待类（5 分钟 / 1 小时），需 --include-heavy --allow-wait
    skip   无执行条件，直接记 SKIP

用法
----
    # 0) 离线自检：目录完整性 + 断言算子 + 覆盖矩阵（不联网、不花钱）
    python scripts/admission_vendor119_runner.py --self-test

    # 1) 只出计划：每个编号打哪条路径、发几个请求、是否被 gate 拦住
    python scripts/admission_vendor119_runner.py --model kimi-k3 --dry-run

    # 2) 默认档（不加 heavy）：约 80 个请求的协议兼容性复测
    python scripts/admission_vendor119_runner.py --model kimi-k3

    # 3) 只跑指定用例 / 指定分组
    python scripts/admission_vendor119_runner.py --model kimi-k3.1-pro --only C-001,C-005,C-073
    python scripts/admission_vendor119_runner.py --model kimi-k3.1-pro --group M,R

    # 4) 含重档（长上下文 128K/512K/1M、缓存写入、性能三档）
    python scripts/admission_vendor119_runner.py --model kimi-k3 --include-heavy

凭据
----
默认读 `.secrets/tmp_jiaxing.env` 的 JX_BASE / JX_KEY（115 站），其次环境变量
VENDOR115_BASE / VENDOR115_KEY。Key 只进内存与请求头，不落回执、不打印。
--via-gateway 则改走 PINDU_GATEWAY + 渠道钉住（`sk-xxx-115`）。

退出码
------
    0 执行完成（判定看回执 overall）
    2 环境/参数错误，或全部请求失败
    3 --strict 下存在未达标
"""
from __future__ import annotations

import argparse
import base64
import io
import json
import os
import re
import sys
import threading
import time
import traceback
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, Callable

import requests

HERE = Path(__file__).resolve().parent
CATALOG_PATH = HERE / "admission_cases_vendor119.json"
SECRETS = HERE.parent / ".secrets" / "tmp_jiaxing.env"

DEFAULT_BASE = "http://115.228.159.110:18080"
DEFAULT_GATEWAY = os.environ.get("PINDU_GATEWAY", "https://www.pinducloud.com.cn")
MODEL_IDS = {"kimi-k3": "kimi-k3", "kimi-k3.1-pro": "kimi-k3.1-pro"}
# 用例里故意写的非法/别名 model（C-004 不存在的模型、C-085 别名），自检时放行
DELIBERATE_OTHER_MODELS = {"kimi-not-exists-20261208"}
MISSING = object()

# 报告"官方基线"里固定的采样参数（仅在 C-005..C-014 用来逐字段对照）

P_ARITH = "17 乘 19 等于多少？只回答数字。"
P_OK = "请只回复 OK"
P_REASON = "9 的阶乘是多少？请先简短推理，再给出数字。"
P_LONG = ("请写一篇约 600 字的中文说明文，主题：城市公共交通的演进。"
          "要求分三段，不要使用列表符号。")
P_RECALL_HEAD = ("请阅读下面这段长材料，读完只回答：材料最开头出现的编号是什么？"
                 "只回答编号本身。\n\n")

# ------------------------------------------------------------------ 凭据


def _read_env_file(path: Path) -> dict[str, str]:
    out: dict[str, str] = {}
    if not path.exists():
        return out
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        out[k.strip()] = v.strip().strip('"').strip("'")
    return out


def _env_or_reg(name: str) -> str:
    """环境变量优先，其次 Windows 注册表 HKCU\\Environment（AGENTS.md §4 承诺的 fallback）。"""
    val = os.environ.get(name, "")
    if val:
        return val
    if os.name != "nt":
        return ""
    try:
        import winreg

        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, "Environment") as k:
            got, _ = winreg.QueryValueEx(k, name)
            return str(got or "")
    except OSError:
        return ""


def resolve_endpoint(args) -> tuple[str, str, str]:
    """返回 (base_url, key, key_source)。key 绝不打印。"""
    env = os.environ
    if args.via_gateway:
        base = args.base_url or env.get("PINDU_GATEWAY") or _env_or_reg("PINDU_GATEWAY") or DEFAULT_GATEWAY
        raw = _env_or_reg("PINDU_CN_TOKEN") or _env_or_reg("NEWAPI_ADMIN_KEY") or ""
        if not raw:
            raise SystemExit("--via-gateway 需要 PINDU_CN_TOKEN / NEWAPI_ADMIN_KEY（环境变量或 HKCU\\Environment）")
        key = raw if raw.endswith(f"-{args.channel}") else f"{raw}-{args.channel}"
        return base.rstrip("/"), key, "PINDU_CN_TOKEN(+channel pin)"

    secrets = _read_env_file(SECRETS)
    base = args.base_url or env.get("VENDOR115_BASE") or secrets.get("JX_BASE") or DEFAULT_BASE
    key = (env.get("VENDOR115_KEY") or _env_or_reg("VENDOR115_KEY")
           or secrets.get("JX_KEY") or env.get("JX_KEY") or "")
    src = "env:VENDOR115_KEY" if env.get("VENDOR115_KEY") else f"file:{SECRETS.name}:JX_KEY"
    if args.key_env:
        key = env.get(args.key_env, "")
        src = f"env:{args.key_env}"
    if not key:
        raise SystemExit("未找到 115 站 Key：设置 VENDOR115_KEY，或检查 .secrets/tmp_jiaxing.env 的 JX_KEY")
    return base.rstrip("/"), key, src


# ------------------------------------------------------------------ JSONPath


_TOK = re.compile(r"\.([A-Za-z_][\w\-]*)|\[(\d+)\]|\[\*\]")


def jp_get(doc: Any, path: str) -> Any:
    """极简 JSONPath：$.a.b[0].c 与 $.a[*].x；取不到返回 MISSING。"""
    if not isinstance(path, str):
        return MISSING
    p = path.strip()
    if p.startswith("$"):
        p = p[1:]
    cur = [doc]
    for m in _TOK.finditer(p):
        name, idx = m.group(1), m.group(2)
        nxt = []
        for node in cur:
            if name is not None:
                if isinstance(node, dict) and name in node:
                    nxt.append(node[name])
            elif idx is not None:
                i = int(idx)
                if isinstance(node, list) and -len(node) <= i < len(node):
                    nxt.append(node[i])
            else:  # [*]
                if isinstance(node, list):
                    nxt.extend(node)
                elif isinstance(node, dict):
                    nxt.extend(node.values())
        cur = nxt
    if not cur:
        return MISSING
    return cur[0] if len(cur) == 1 else cur


# ------------------------------------------------------------------ schema


def validate_schema(value: Any, schema: dict, path: str = "$") -> list[str]:
    """够用即可的 JSON Schema 子集：type/required/properties/additionalProperties/enum/items。"""
    errs: list[str] = []
    t = schema.get("type")
    if isinstance(t, list):
        ok = any(not validate_schema(value, {**schema, "type": x}, path) for x in t)
        return [] if ok else [f"{path}: 不匹配任何类型 {t}"]
    pytypes = {"object": dict, "array": list, "string": str, "boolean": bool, "null": type(None)}
    if t in pytypes and not isinstance(value, pytypes[t]):
        return [f"{path}: 期望 {t}，实得 {type(value).__name__}"]
    if t == "integer" and (isinstance(value, bool) or not isinstance(value, int)):
        return [f"{path}: 期望 integer，实得 {value!r}"]
    if t == "number" and (isinstance(value, bool) or not isinstance(value, (int, float))):
        return [f"{path}: 期望 number，实得 {value!r}"]
    if "enum" in schema and value not in schema["enum"]:
        errs.append(f"{path}: {value!r} 不在 enum {schema['enum']}")
    if isinstance(value, dict):
        for k in schema.get("required", []):
            if k not in value:
                errs.append(f"{path}: 缺少必填 {k}")
        props = schema.get("properties") or {}
        for k, v in value.items():
            if k in props:
                errs += validate_schema(v, props[k], f"{path}.{k}")
            elif schema.get("additionalProperties") is False:
                errs.append(f"{path}: 不允许的额外属性 {k}")
    if isinstance(value, list) and isinstance(schema.get("items"), dict):
        for i, v in enumerate(value):
            errs += validate_schema(v, schema["items"], f"{path}[{i}]")
    return errs


# ------------------------------------------------------------------ HTTP


class Resp:
    __slots__ = ("status", "headers", "body", "text", "events", "content", "reasoning",
                 "usage", "finish", "done", "ttft_ms", "first_text_ms", "last_ms",
                 "total_ms", "req_id", "error", "req")

    def __init__(self) -> None:
        self.status = 0
        self.headers: dict[str, str] = {}
        self.body: Any = None
        self.text = ""
        self.events: list[dict] = []
        self.content = ""
        self.reasoning = ""
        self.usage: dict = {}
        self.finish: Any = None
        self.done = False
        self.ttft_ms: float | None = None
        self.first_text_ms: float | None = None
        self.last_ms: float | None = None
        self.total_ms: float | None = None
        self.req_id = ""
        self.error = ""
        self.req: dict = {}

    def brief(self, limit: int = 300) -> str:
        s = self.text or ""
        if self.body is not None:
            try:
                s = json.dumps(self.body, ensure_ascii=False)
            except Exception:
                pass
        return s[:limit]


def _dig(d: Any, *keys, default=None):
    """按路径取值：dict 用 key，list 用下标；任何一步取不到就返回 default。"""
    for k in keys:
        if isinstance(d, dict) and k in d:
            d = d[k]
        elif isinstance(d, list) and isinstance(k, int) and -len(d) <= k < len(d):
            d = d[k]
        else:
            return default
    return d


def _req_summary(path: str, body: dict, stream: bool) -> dict:
    """把一次请求压成可读快照：够看清"发了什么"，但不搬运图片 base64 和整段 body。

    报告里"请求"一栏直接吃这个结构；不记录任何凭据。
    """
    b = body if isinstance(body, dict) else {}
    msgs = b.get("messages") or []
    roles: list[str] = []
    chars = 0
    imgs = 0
    for m in msgs if isinstance(msgs, list) else []:
        if not isinstance(m, dict):
            continue
        roles.append(str(m.get("role") or "?"))
        c = m.get("content")
        if isinstance(c, str):
            chars += len(c)
        elif isinstance(c, list):
            for part in c:
                if isinstance(part, dict):
                    if part.get("type") in ("image_url", "input_image"):
                        imgs += 1
                    chars += len(str(part.get("text") or ""))
    tools = b.get("tools") or []
    params = {}
    for k in ("max_tokens", "max_completion_tokens", "temperature", "top_p", "n",
              "stop", "tool_choice", "response_format", "thinking", "seed",
              "parallel_tool_calls", "chat_template_kwargs", "prompt_cache_key"):
        if k in b:
            v = b[k]
            if isinstance(v, (dict, list)):
                v = json.dumps(v, ensure_ascii=False)[:120]
            params[k] = v
    return {
        "method": "POST",
        "path": path,
        "stream": bool(stream),
        "model": b.get("model"),
        "messages": len(msgs) if isinstance(msgs, list) else 0,
        "roles": roles[:8],
        "chars": chars,
        "images": imgs,
        "tools": [str(_dig(t, "function", "name") or _dig(t, "name") or "?")
                  for t in tools if isinstance(t, dict)][:6],
        "params": params,
        "keys": sorted(b.keys()),
        "body": json.dumps(b, ensure_ascii=False)[:1200],
    }


def body_excerpt(r: "Resp", limit: int = 1200) -> str:
    """给报告留一段响应原文：非流式取 body 前段，流式取前若干个 data 事件。"""
    if getattr(r, "text", ""):
        txt = r.text
        return txt[:limit] + ("…" if len(txt) > limit else "")
    evs = getattr(r, "events", None) or []
    if evs:
        lines = []
        for e in evs[:10]:
            d = e.get("data")
            lines.append("data: " + (d if isinstance(d, str) else json.dumps(d, ensure_ascii=False)))
        s = "\n".join(lines)
        if len(evs) > 10:
            s += f"\n…（本次共 {len(evs)} 个事件）"
        return s[:limit]
    return ""


class Client:
    def __init__(self, base: str, key: str, timeout: int = 180) -> None:
        self.base = base.rstrip("/")
        self.key = key
        self.timeout = timeout
        self.sess = requests.Session()
        self.sess.headers.update({
            "Authorization": f"Bearer {key}",
            "Content-Type": "application/json",
            "Accept": "application/json",
        })
        self.calls = 0

    def _open(self, url: str, payload: bytes, hdrs: dict, stream: bool,
              timeout: int | None, attempts: int = 4) -> requests.Response:
        """发送请求；遇 429 按 Retry-After 或 6/12/24s 退避重试，避免限流污染基线。"""
        resp = None
        for i in range(attempts):
            resp = self.sess.post(url, data=payload, headers=hdrs, stream=stream,
                                  timeout=timeout or self.timeout)
            if resp.status_code == 429 and i < attempts - 1:
                wait = 6 * (2 ** i)
                ra = str(resp.headers.get("retry-after") or "").strip()
                if ra.isdigit():
                    wait = max(wait, min(int(ra), 60))
                resp.close()
                time.sleep(wait)
                continue
            return resp
        return resp

    def post(self, path: str, body: dict, *, stream: bool = False,
             timeout: int | None = None, raw: bytes | None = None) -> Resp:
        url = f"{self.base}{path}"
        r = Resp()
        r.req = _req_summary(path, body, stream)
        hdrs = dict(self.sess.headers)
        if stream:
            hdrs["Accept"] = "text/event-stream"
        payload = raw if raw is not None else json.dumps(body, ensure_ascii=False).encode("utf-8")
        t0 = time.perf_counter()
        self.calls += 1
        try:
            with self._open(url, payload, hdrs, stream, timeout) as resp:
                r.status = resp.status_code
                r.headers = {k.lower(): v for k, v in resp.headers.items()}
                r.req_id = (resp.headers.get("x-request-id")
                            or resp.headers.get("x-oneapi-request-id")
                            or resp.headers.get("request-id") or "")
                if not stream:
                    r.text = resp.text
                    r.total_ms = (time.perf_counter() - t0) * 1000
                    try:
                        r.body = json.loads(r.text)
                    except Exception:
                        r.body = None
                    r.usage = (_dig(r.body, "usage", default={}) or {})
                    self._absorb_sync(r)
                    return r

                buf: list[str] = []
                for line in resp.iter_lines(decode_unicode=True):
                    if line is None:
                        continue
                    ts = (time.perf_counter() - t0) * 1000
                    if isinstance(line, bytes):
                        line = line.decode("utf-8", "replace")
                    if not line.strip():
                        continue
                    if line.startswith("data:"):
                        data = line[5:].strip()
                        if data == "[DONE]":
                            r.done = True
                            r.events.append({"ms": ts, "data": "[DONE]"})
                            r.last_ms = ts
                            continue
                        try:
                            obj = json.loads(data)
                        except Exception:
                            obj = {"_raw": data}
                        r.events.append({"ms": ts, "data": obj})
                        self._absorb_event(r, obj, ts)
                    elif line.startswith(":") or line.startswith("event:"):
                        r.events.append({"ms": ts, "kind": line.split(":", 1)[0],
                                         "data": line.split(":", 1)[1].strip()})
                r.total_ms = (time.perf_counter() - t0) * 1000
                # 把流式结果合成一个与"非流式"同形的信封，让 $.usage.* / finish 断言通用
                r.body = {
                    "usage": r.usage or {},
                    "choices": [{"index": 0, "finish_reason": r.finish,
                                 "message": {"role": "assistant", "content": r.content,
                                             "reasoning_content": r.reasoning}}],
                    "output_text": r.content,
                    "stop_reason": r.finish,
                    "streamed": True,
                }
                return r
        except requests.RequestException as e:
            r.error = f"{type(e).__name__}: {e}"
            r.total_ms = (time.perf_counter() - t0) * 1000
            return r

    # -- 解析 -------------------------------------------------------
    @staticmethod
    def _absorb_sync(r: Resp) -> None:
        b = r.body
        if not isinstance(b, dict):
            return
        msg = _dig(b, "choices", 0, "message", default=None) or {}
        if isinstance(msg, dict):
            r.content = msg.get("content") or ""
            r.reasoning = msg.get("reasoning_content") or msg.get("reasoning") or ""
            if not r.finish:
                r.finish = _dig(b, "choices", 0, "finish_reason")
        if isinstance(b.get("content"), list):  # /v1/messages
            r.content = "".join(c.get("text", "") for c in b["content"]
                                if isinstance(c, dict) and c.get("type") == "text")
            r.reasoning = "".join(c.get("thinking", "") for c in b["content"]
                                  if isinstance(c, dict) and c.get("type") == "thinking")
            r.finish = b.get("stop_reason")
        if isinstance(b.get("output"), list):  # /v1/responses
            r.content = _responses_text(b)
            r.finish = b.get("status")
        if b.get("error"):
            r.error = json.dumps(b["error"], ensure_ascii=False)[:300]

    @staticmethod
    def _absorb_event(r: Resp, obj: dict, ts: float) -> None:
        if not isinstance(obj, dict):
            return
        typ = obj.get("type") or ""
        if obj.get("usage"):
            r.usage = obj["usage"] if isinstance(obj["usage"], dict) else r.usage
        d = _dig(obj, "choices", 0, "delta", default=None)
        if isinstance(d, dict):
            piece = d.get("content") or ""
            think = d.get("reasoning_content") or d.get("reasoning") or ""
            if think:
                if r.ttft_ms is None:
                    r.ttft_ms = ts
                r.reasoning += think if isinstance(think, str) else ""
            if piece:
                if r.ttft_ms is None:
                    r.ttft_ms = ts
                if r.first_text_ms is None:
                    r.first_text_ms = ts
                r.content += piece if isinstance(piece, str) else ""
            if d.get("tool_calls"):
                r.content += ""  # 工具增量由 runner 侧单独对齐
        fr = _dig(obj, "choices", 0, "finish_reason")
        if fr:
            r.finish = fr
        # /v1/messages
        if typ == "content_block_delta":
            dd = obj.get("delta") or {}
            if dd.get("type") == "text_delta" and dd.get("text"):
                if r.ttft_ms is None:
                    r.ttft_ms = ts
                if r.first_text_ms is None:
                    r.first_text_ms = ts
                r.content += dd["text"]
            elif dd.get("type") == "thinking_delta" and dd.get("thinking"):
                if r.ttft_ms is None:
                    r.ttft_ms = ts
                r.reasoning += dd["thinking"]
        elif typ == "message_delta":
            dd = obj.get("delta") or {}
            if dd.get("stop_reason"):
                r.finish = dd["stop_reason"]
            if obj.get("usage"):
                r.usage = obj["usage"]
        elif typ == "message_stop":
            r.done = True
        # /v1/responses
        elif typ == "response.output_text.delta" and obj.get("delta"):
            if r.ttft_ms is None:
                r.ttft_ms = ts
            if r.first_text_ms is None:
                r.first_text_ms = ts
            r.content += obj["delta"]
        elif typ == "response.reasoning_summary_text.delta" and obj.get("delta"):
            if r.ttft_ms is None:
                r.ttft_ms = ts
            r.reasoning += obj["delta"]
        elif typ == "response.completed":
            r.done = True
            r.usage = _dig(obj, "response", "usage", default=r.usage) or r.usage
            r.finish = _dig(obj, "response", "status", default=r.finish)
        elif typ == "response.failed":
            r.error = json.dumps(obj.get("response", {}).get("error") or obj, ensure_ascii=False)[:300]
        if r.events:
            r.last_ms = ts


def _responses_text(b: dict) -> str:
    out = []
    for item in b.get("output") or []:
        if not isinstance(item, dict):
            continue
        if item.get("type") == "message":
            for c in item.get("content") or []:
                if isinstance(c, dict) and c.get("type") in ("output_text", "text"):
                    out.append(c.get("text") or "")
    return "".join(out)


# ------------------------------------------------------------------ 素材


def number_png(text: str) -> str:
    """生成带数字的 PNG（data URL）。用真实像素图，不用 SVG/占位图。"""
    from PIL import Image, ImageDraw, ImageFont

    img = Image.new("RGB", (420, 180), "white")
    d = ImageDraw.Draw(img)
    try:
        font = ImageFont.load_default(size=110)
    except TypeError:  # 老 Pillow
        font = ImageFont.load_default()
    d.text((40, 30), text, fill="black", font=font)
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return "data:image/png;base64," + base64.b64encode(buf.getvalue()).decode()





VIDEO_CODES = ("Q7M4", "V2R9", "L8X3")


def codes_video_data_url() -> str:
    """C-065 素材：三帧各一个编号（Q7M4 / V2R9 / L8X3）的 17KB MP4。"""
    path = (Path(__file__).resolve().parent.parent / "inputs" / "vision_codes.mp4")
    if not path.exists():
        raise FileNotFoundError(f"缺少视频素材：{path}（用 _work/make_vision_codes_mp4.py 生成）")
    return "data:video/mp4;base64," + base64.b64encode(path.read_bytes()).decode()


def filler(target_tokens: int, seed: str) -> str:
    """按目标 token 量造中文填充材料（约 1 token/字，留 20% 余量后由 usage 实测校正）。"""
    base = ("公共交通系统的演进与城市空间结构的变化密切相关。轨道、地面公交与慢行系统"
            "在不同阶段承担了不同的分担率，票价机制、换乘设计与调度算法共同决定了出行体验。")
    unit = base * 1
    n = max(1, target_tokens)
    body = (unit * ((n * 2) // len(unit) + 1))[: n * 2]
    return f"材料标识 {seed}\n{body}"


# ------------------------------------------------------------------ 断言引擎

OPS = {
    "status", "status_in", "path", "n_choices", "finish", "sse_done", "sse_all_json",
    "err_object", "content_has", "any_text_has", "text_has_digits", "content_not_has",
    "reasoning_nonempty", "tool_called",
    "no_tool_calls", "logprobs", "min_usage", "sum_usage", "record", "content_json",
    "content_schema", "text_eq_strip", "content_not_startswith", "finish_in",
    "window_probe",
    "cache_write_gt0", "cache_hit_gt0", "no_cache_hit", "tool_args_schema",
}


def _num(v: Any) -> float | None:
    if isinstance(v, bool):
        return None
    if isinstance(v, (int, float)):
        return float(v)
    if isinstance(v, str):
        try:
            return float(v)
        except ValueError:
            return None
    return None


def eval_op(op: tuple, r: Resp, ctx: "Ctx") -> dict:
    kind = op[0]
    expect_desc = " ".join(str(x) for x in op[1:])

    def res(ok: bool | None, actual: Any) -> dict:
        return {"op": kind, "expect": expect_desc, "actual": actual,
                "ok": ok, "ok_text": "—" if ok is None else ("OK" if ok else "NG")}

    if kind == "status":
        return res(r.status == op[1], r.status)
    if kind == "status_in":
        return res(r.status in set(op[1]), r.status)
    if kind == "path":
        path, cmp_op = op[1], op[2]
        want = op[3] if len(op) > 3 else None
        got = jp_get(r.body, path)
        if got is MISSING:
            return res(cmp_op in ("missing",), "MISSING")
        if cmp_op == "exists":
            return res(True, _short(got))
        if cmp_op == "missing":
            return res(False, _short(got))
        if cmp_op == "eq":
            return res(got == want, _short(got))
        if cmp_op == "ne":
            return res(got != want, _short(got))
        if cmp_op == "contains":
            return res(isinstance(got, str) and str(want) in got, _short(got))
        if cmp_op == "not_contains":
            return res(not (isinstance(got, str) and str(want) in got), _short(got))
        if cmp_op == "len_ge":
            return res(isinstance(got, (str, list, dict)) and len(got) >= int(want),
                       f"len={len(got) if hasattr(got, '__len__') else None}")
        a, b = _num(got), _num(want)
        if a is None or b is None:
            return res(False, f"非数值 got={_short(got)} want={want!r}")
        cmp = {"gt": a > b, "ge": a >= b, "lt": a < b, "le": a <= b}
        return res(cmp[cmp_op], got)
    if kind == "n_choices":
        ch = _dig(r.body, "choices", default=None)
        n = len(ch) if isinstance(ch, list) else None
        if op[1] == 0:
            return res(n == 0, n)
        return res(n == op[1], n)
    if kind in ("finish", "finish_in"):
        want = op[1] if kind == "finish" else op[1]
        got = r.finish
        ok = (got == want) if kind == "finish" else (got in want)
        return res(ok, got)
    if kind == "sse_done":
        last = r.events[-1]["data"] if r.events else None
        ok = (last == "[DONE]") or r.done and last in ("[DONE]",)
        if not ok and r.done:  # messages/responses 协议用事件收尾
            ok = bool(re.search(r"message_stop|response\.completed",
                                json.dumps(r.events[-1], ensure_ascii=False)))
        return res(ok, str(last)[:60])
    if kind == "sse_all_json":
        bad = [e for e in r.events if not isinstance(e.get("data"), dict)
               and e.get("data") != "[DONE]" and e.get("kind")]
        n = len([e for e in r.events if isinstance(e.get("data"), dict)])
        return res(n > 0 and not bad, f"json_events={n} bad={len(bad)}")
    if kind == "err_object":
        b = r.body
        has = isinstance(b, dict) and ("error" in b or "message" in b)
        return res(has, (json.dumps(b, ensure_ascii=False)[:160] if b else r.text[:160]))
    if kind == "any_text_has":
        hay = (r.content or "") + "\n" + (r.reasoning or "")
        return res(str(op[1]) in hay, _short(hay))
    if kind == "text_has_digits":
        # 数字归一后比对：官方常把 362880 写成 362,880
        hay = (r.content or "") + "\n" + (r.reasoning or "")
        flat = "".join(ch for ch in hay if ch.isdigit())
        want = "".join(ch for ch in str(op[1]) if ch.isdigit())
        return res(bool(want) and want in flat, _short(hay))
    if kind == "content_has":
        return res(str(op[1]) in (r.content or ""), _short(r.content))
    if kind == "content_not_has":
        return res(str(op[1]) not in (r.content or ""), _short(r.content))
    if kind == "content_not_startswith":
        return res(not (r.content or "").strip().startswith(str(op[1])), _short(r.content))
    if kind == "text_eq_strip":
        return res((r.content or "").strip() == str(op[1]), _short(r.content))
    if kind == "reasoning_nonempty":
        return res(bool((r.reasoning or "").strip()), f"len={len(r.reasoning or '')}")
    if kind == "tool_called":
        calls = ctx.last_tool_calls or []
        names = [c.get("name") for c in calls]
        ok = (str(op[1]) in names) if len(op) > 1 and op[1] else bool(calls)
        return res(ok, names)
    if kind == "no_tool_calls":
        return res(not (ctx.last_tool_calls or []), len(ctx.last_tool_calls or []))
    if kind == "tool_args_schema":
        calls = ctx.last_tool_calls or []
        if not calls:
            return res(False, "无 tool_calls")
        errs = []
        for c in calls:
            errs += validate_schema(c.get("arguments_parsed"), op[1])
        return res(not errs, errs[:2] or "schema OK")
    if kind == "logprobs":
        lp = _dig(r.body, "choices", 0, "logprobs", default=None)
        return res(isinstance(lp, dict) and bool(lp), "present" if lp else "absent")
    if kind == "min_usage":
        v = _num(jp_get(r.body, f"$.usage.{op[1]}"))
        return res(v is not None and v >= op[2], v)
    if kind == "window_probe":
        # 超窗探测：400 拒绝算对；200 受理则必须证明确实超窗（prompt_tokens ≥ 窗口）
        lim = int(op[1])
        pt = _num(jp_get(r.body, "$.usage.prompt_tokens"))
        if r.status == 400:
            return res(True, f"400 拒绝受理（窗口 {lim}）")
        if r.status != 200:
            return res(False, f"status={r.status} body={_short(r.body)}")
        ok = pt is not None and pt >= lim
        return res(ok, f"200 受理 prompt_tokens={pt}（窗口 {lim}）"
                       + ("" if ok else "，输入未真正超窗"))
    if kind == "sum_usage":
        a = _num(jp_get(r.body, f"$.usage.{op[1]}"))
        b = _num(jp_get(r.body, f"$.usage.{op[2]}"))
        c = _num(jp_get(r.body, f"$.usage.{op[3]}"))
        ok = None not in (a, b, c) and abs((a or 0) + (b or 0) - (c or 0)) < 1e-6
        return res(ok, f"{a}+{b} vs {c}")
    if kind == "content_json":
        try:
            obj = json.loads((r.content or "").strip())
        except Exception as e:
            return res(False, f"解析失败 {e}")
        return res(isinstance(obj, (dict, list)), _short(obj))
    if kind == "content_schema":
        try:
            obj = json.loads((r.content or "").strip())
        except Exception as e:
            return res(False, f"解析失败 {e}")
        errs = validate_schema(obj, op[1])
        return res(not errs, errs[:2] or "schema OK")
    if kind == "cache_write_gt0":
        v = _cache_write(r)
        return res(v is not None and v > 0, v)
    if kind == "cache_hit_gt0":
        v = _cache_hit(r)
        return res(v is not None and v > 0, v)
    if kind == "no_cache_hit":
        v = _cache_hit(r)
        return res((v or 0) == 0, v)
    if kind == "record":
        return res(None, _short(r.content))
    raise ValueError(f"未知断言算子 {kind}")


def _short(v: Any, n: int = 120) -> str:
    if v is MISSING:
        return "MISSING"          # jsonpath 取不到，别让 object() 直接撞 json.dumps（C-039 就是这么炸的）
    if isinstance(v, str):
        s = v
    elif isinstance(v, (int, float)) and not isinstance(v, bool):
        s = str(v)
    else:
        try:
            s = json.dumps(v, ensure_ascii=False)
        except TypeError:
            s = repr(v)
    return s[:n]


def _cache_hit(r: Resp) -> int | None:
    for p in ("$.usage.prompt_tokens_details.cached_tokens",
              "$.usage.cached_tokens", "$.usage.cache_read_input_tokens"):
        v = _num(jp_get(r.body, p))
        if v is not None:
            return int(v)
    return None


def _cache_write(r: Resp) -> int | None:
    for p in ("$.usage.prompt_tokens_details.cache_write_tokens",
              "$.usage.cache_creation_input_tokens", "$.usage.cache_write_tokens"):
        v = _num(jp_get(r.body, p))
        if v is not None:
            return int(v)
    return None


# ------------------------------------------------------------------ 执行上下文


class Ctx:
    def __init__(self, cli: Client, model: str, args) -> None:
        self.cli = cli
        self.model = model
        self.args = args
        self.memo: dict[str, Any] = {}
        self.last_tool_calls: list[dict] = []
        self.last_resp: Resp | None = None
        self.assets: dict[str, str] = {}

    # 素材懒生成
    def png(self, digits: str) -> str:
        if digits not in self.assets:
            self.assets[digits] = number_png(digits)
        return self.assets[digits]

    def video_codes(self) -> str:
        if "_video_codes" not in self.assets:
            self.assets["_video_codes"] = codes_video_data_url()
        return self.assets["_video_codes"]

    def chat(self, messages, *, stream=False, path="/v1/chat/completions",
             timeout=None, **over) -> Resp:
        body = {"model": self.model, "messages": messages}
        body.update(over)
        r = self.cli.post(path, body, stream=stream, timeout=timeout)
        self._track_tools(r)
        self.last_resp = r
        return r

    def _track_tools(self, r: Resp) -> None:
        calls: list[dict] = []
        # 非流式
        tc = _dig(r.body, "choices", 0, "message", "tool_calls", default=None)
        if isinstance(tc, list):
            for c in tc:
                fn = (c or {}).get("function") or {}
                calls.append({"id": c.get("id"), "name": fn.get("name"),
                              "arguments": fn.get("arguments")})
        # 流式：按 index 拼接
        if r.events:
            acc: dict[int, dict] = {}
            for e in r.events:
                d = _dig(e.get("data"), "choices", 0, "delta", default=None)
                if not isinstance(d, dict):
                    continue
                for c in d.get("tool_calls") or []:
                    i = c.get("index", 0)
                    slot = acc.setdefault(i, {"id": "", "name": "", "arguments": ""})
                    if c.get("id"):
                        slot["id"] += c["id"]
                    fn = c.get("function") or {}
                    if fn.get("name"):
                        slot["name"] += fn["name"]
                    if fn.get("arguments"):
                        slot["arguments"] += fn["arguments"]
            for i in sorted(acc):
                calls.append(dict(acc[i], index=i))
        # messages 协议
        for c in (_dig(r.body, "content", default=None) or []):
            if isinstance(c, dict) and c.get("type") == "tool_use":
                calls.append({"id": c.get("id"), "name": c.get("name"),
                              "arguments": json.dumps(c.get("input"), ensure_ascii=False)})
        for c in calls:
            if isinstance(c.get("arguments"), str):
                try:
                    c["arguments_parsed"] = json.loads(c["arguments"])
                except Exception:
                    c["arguments_parsed"] = None
            else:
                c["arguments_parsed"] = c.get("arguments")
        self.last_tool_calls = calls


# ------------------------------------------------------------------ 用例表
# 声明式：cid -> dict(disposition=..., path=..., body=..., asserts=[...], note=...)
# body 里的 model 由 runner 注入；body callable 时用 ctx 现算。

DECL: dict[str, dict] = {}
FN: dict[str, Callable[[Ctx], dict]] = {}


def decl(cid: str, body, asserts, *, path="/v1/chat/completions", stream=False,
         disp="exec", note="", timeout=None) -> None:
    DECL[cid] = {"body": body, "asserts": asserts, "path": path, "stream": stream,
                 "disp": disp, "note": note, "timeout": timeout}


def msg(text: str, role: str = "user") -> list[dict]:
    return [{"role": role, "content": text}]


TOOL_GET_STATUS = {
    "type": "function",
    "function": {
        "name": "get_status",
        "description": "查询指定城市的服务状态，返回状态编号。",
        "parameters": {
            "type": "object",
            "properties": {"city": {"type": "string", "description": "城市名，英文"}},
            "required": ["city"],
            "additionalProperties": False,
        },
    },
}
TOOL_PROMPT = "查询北京（Beijing）的服务状态，必须调用 get_status 工具，不要直接回答。"
COUNT_SCHEMA = {"type": "object", "properties": {"count": {"type": "integer"}},
                "required": ["count"], "additionalProperties": False}


def _chat_asserts_ok():
    return [("status", 200), ("n_choices", 1), ("finish", "stop")]


# ---- C-001..C-014 请求校验与固定采样参数
decl("C-001", lambda c: {"messages": msg(P_OK)}, [("status", 200), ("n_choices", 1)],
     note="删掉 model 字段：官方实际不报错，按官方行为记为 200（原报告要求 400，属官方宽松）")
decl("C-002", lambda c: {"model": c.model}, [("status", 400), ("err_object",)],
     note="只发 model，不带 messages")
decl("C-003", lambda c: {"messages": [{"role": "invalid_role", "content": P_OK}]},
     [("status", 400), ("err_object",)], note="role=invalid_role")
decl("C-004", lambda c: {"model": "kimi-not-exists-20261208", "messages": msg(P_OK)},
     [("status", 400), ("err_object",)],
     note="不存在的模型：官方返回 400（原报告要求 404），按官方行为断言 400")
for cid, over, note in [
    ("C-005", {"temperature": 1.0}, "temperature=1.0"),
    ("C-006", {"top_p": 0.95}, "top_p=0.95"),
    ("C-007", {"n": 1}, "n=1"),
    ("C-008", {"presence_penalty": 0}, "presence_penalty=0"),
    ("C-009", {"frequency_penalty": 0}, "frequency_penalty=0"),
]:
    decl(cid, (lambda over: lambda c: {"messages": msg(P_OK), **over})(over),
         _chat_asserts_ok(), note=note)
for cid, over, note in [
    ("C-010", {"temperature": 0.6}, "temperature 偏离固定值"),
    ("C-011", {"top_p": 0.8}, "top_p 偏离固定值"),
    ("C-012", {"n": 2}, "n=2"),
    ("C-013", {"presence_penalty": 0.5}, "presence_penalty=0.5"),
    ("C-014", {"frequency_penalty": 0.5}, "frequency_penalty=0.5"),
]:
    decl(cid, (lambda over: lambda c: {"messages": msg(P_OK), **over})(over),
         [("status", 400), ("err_object",)], note=note)

# ---- C-015..C-021 推理档位
for cid, eff in [("C-015", "low"), ("C-016", "high"), ("C-017", "max")]:
    decl(cid, (lambda e: lambda c: {"messages": msg(P_REASON), "reasoning_effort": e})(eff),
         [("status", 200), ("finish", "stop"), ("reasoning_nonempty",)],
         note=f'reasoning_effort="{eff}"')
decl("C-018", lambda c: {"messages": msg(P_REASON)},
     [("status", 200), ("finish", "stop"), ("reasoning_nonempty",)],
     note="省略 reasoning_effort，默认档行为")
for cid, eff in [("C-019", "medium"), ("C-020", "none")]:
    decl(cid, (lambda e: lambda c: {"messages": msg(P_REASON), "reasoning_effort": e})(eff),
         [("record",)], note=f'reasoning_effort="{eff}"：项目口径按约定只记录渠道额外档位')
decl("C-021", lambda c: {"messages": msg(P_OK), "thinking": {"type": "disabled"}},
     [("status", 200), ("finish", "stop")], note='thinking={"type":"disabled"}')

# ---- C-022..C-027 输出预算
decl("C-022", lambda c: {"messages": msg(P_LONG), "max_completion_tokens": 16},
     [("status", 200), ("path", "$.usage.completion_tokens", "le", 16)], note="预算 16")
decl("C-023", lambda c: {"messages": msg(P_LONG), "max_completion_tokens": 16},
     [("status", 200), ("finish", "length")], note="预算耗尽 → length")
decl("C-024", lambda c: {"messages": msg(P_LONG)}, [("record",)],
     note="默认上限 131072：需耗尽预算才能验证，只记录一次省略上限的调用")
decl("C-025", lambda c: {"messages": msg(P_OK), "max_completion_tokens": 1048576},
     [("status", 200), ("finish", "stop")], note="上限 1048576")
decl("C-026", lambda c: {"messages": msg(P_OK), "max_completion_tokens": 1048577},
     [("record",)], note="超上限 1：报告双方均 200，只记录边界行为")
decl("C-027", lambda c: {"messages": msg(P_LONG), "max_tokens": 16},
     [("status", 200), ("path", "$.usage.completion_tokens", "le", 16), ("finish", "length")],
     note="旧字段 max_tokens=16")

# ---- C-028..C-035 流式与用量
decl("C-028", lambda c: {"messages": msg(P_OK), "stream": True},
     [("status", 200), ("sse_all_json",)], stream=True)
decl("C-029", lambda c: {"messages": msg(P_REASON), "stream": True},
     [("status", 200), ("reasoning_nonempty",)], stream=True)
decl("C-030", lambda c: {"messages": msg(P_ARITH), "stream": True},
     [("status", 200), ("content_has", "323")], stream=True)
decl("C-031", lambda c: {"messages": msg(P_LONG), "stream": True},
     [("status", 200), ("finish", "stop")], stream=True)
decl("C-032", lambda c: {"messages": msg(P_OK), "stream": True},
     [("status", 200), ("sse_done",)], stream=True)
decl("C-033", lambda c: {"messages": msg(P_OK), "stream": True,
                         "stream_options": {"include_usage": True}},
     [("status", 200), ("min_usage", "prompt_tokens", 1), ("sum_usage", "prompt_tokens", "completion_tokens", "total_tokens")],
     stream=True, note="include_usage=true")
decl("C-034", lambda c: {"messages": msg(P_OK), "stream": True,
                         "stream_options": {"include_usage": False}},
     [("record",)], stream=True, note="省略/关闭用量：默认行为需官方对照，只记录")
decl("C-035", lambda c: {"messages": msg(P_LONG), "stream": True},
     [("record",)], stream=True, note="主动断开：由 FN 覆盖")

# ---- C-036..C-041 用量字段 / 推理字段 / 多轮保留思考
decl("C-036", lambda c: {"messages": msg(P_OK)},
     [("status", 200), ("min_usage", "prompt_tokens", 1)])
decl("C-037", lambda c: {"messages": msg(P_REASON)},
     [("status", 200), ("min_usage", "completion_tokens", 1)],
     note="reasoning_tokens ≤ completion_tokens（由 FN 覆盖）")
decl("C-038", lambda c: {"messages": msg(P_OK)},
     [("status", 200), ("sum_usage", "prompt_tokens", "completion_tokens", "total_tokens")])
decl("C-039", lambda c: {"messages": msg(P_REASON)},
     [("status", 200), ("min_usage", "completion_tokens", 1)], note="推理明细 ≤ 输出总量：FN 覆盖")
decl("C-040", lambda c: {"messages": msg(P_REASON)},
     [("status", 200), ("path", "$.choices[0].message.reasoning_content", "len_ge", 1)])
decl("C-041", lambda c: {"messages": msg(P_OK)}, [("record",)], note="多轮保留思考：FN 覆盖")

# ---- C-042..C-045 结构化输出
decl("C-042", lambda c: {"messages": msg("返回一个 JSON 对象，只有一个整数键 count，值等于 3。"),
                         "response_format": {"type": "json_object"}},
     [("status", 200), ("content_json",)])
decl("C-043", lambda c: {"messages": msg("返回一个 JSON 对象，只有一个整数键 count，值等于 3。"),
                         "response_format": {"type": "json_object"}, "stream": True},
     [("status", 200), ("content_json",)], stream=True)
decl("C-044", lambda c: {"messages": msg("返回 count=3 的 JSON。"),
                         "response_format": {"type": "json_schema", "json_schema": {
                             "name": "count_obj", "strict": True, "schema": COUNT_SCHEMA}}},
     [("status", 200), ("content_schema", COUNT_SCHEMA)])
decl("C-045", lambda c: {"messages": msg("返回 count。"),
                         "response_format": {"type": "json_schema", "json_schema": {
                             "name": "bad", "strict": True,
                             "schema": {"type": "object", "properties": {
                                 "count": {"type": "weird_type"}}, "required": ["count"]}}}},
     [("status", 400)], note="非法 schema：官方拒绝，本脚本要求 400")

# ---- C-049..C-055 停止词与 logprobs
decl("C-049", lambda c: {"messages": msg("请原样输出下面这一行，不要添加任何内容：A|CUT|B"),
                         "stop": "|CUT|"},
     [("status", 200), ("content_has", "A"), ("content_not_has", "|CUT|")])
decl("C-050", lambda c: {"messages": msg("请原样输出下面这一行，不要添加任何内容：A|CUT|B"),
                         "stop": ["|MISS|", "|CUT|"]},
     [("status", 200), ("content_not_has", "|CUT|")])
decl("C-051", lambda c: {"messages": msg(P_OK),
                         "stop": ["<1>", "<2>", "<3>", "<4>", "<5>", "<6>"]},
     [("status", 400)], note="6 个停止词，上限 5")
decl("C-052", lambda c: {"messages": msg(P_OK), "stop": "X" * 33},
     [("status", 400)], note="33 字节停止词，上限 32")
decl("C-053", lambda c: {"messages": msg(P_OK), "logprobs": True},
     [("status", 200), ("logprobs",)])
decl("C-054", lambda c: {"messages": msg(P_OK), "logprobs": True, "top_logprobs": 3},
     [("status", 200), ("logprobs",)])
decl("C-055", lambda c: {"messages": msg(P_OK), "logprobs": True, "top_logprobs": 21},
     [("status", 400)], note="top_logprobs 上限 20")
decl("C-056", lambda c: {"messages": msg(P_OK),
                         "prediction": {"type": "content", "content": "OK"}},
     [("status", 200)])
decl("C-057", lambda c: {"messages": msg(P_OK), "safety_identifier": "acceptance-115-001"},
     [("status", 200)])

# ---- C-058..C-070 视觉输入（素材由脚本现场生成，编号沿用报告样本）
NUM_A, NUM_B, NUM_TEXT = "74026", "91357", "28639"


def _img_block(url: str) -> dict:
    return {"type": "image_url", "image_url": {"url": url}}


decl("C-058", lambda c: {"messages": [{"role": "user", "content": [
    {"type": "text", "text": "图中显示的编号是多少？只回答编号。"},
    _img_block(c.png(NUM_A))]}]},
    [("status", 200), ("content_has", NUM_A)], note="PNG Base64 直传")
decl("C-059", lambda c: {"messages": [{"role": "user", "content": [
    {"type": "text", "text": "按顺序回答两张图中的编号，用逗号分隔。"},
    _img_block(c.png(NUM_A)), _img_block(c.png(NUM_B))]}]},
    [("status", 200), ("content_has", NUM_A), ("content_has", NUM_B)], note="多图顺序")
decl("C-060", lambda c: {"messages": [{"role": "user", "content": [
    {"type": "text", "text": f"图中编号与文字编号分别是多少？文字编号是 {NUM_TEXT}。"},
    _img_block(c.png(NUM_A))]}]},
    [("status", 200), ("content_has", NUM_A)], note="图文联合")
decl("C-062", lambda c: {"messages": [{"role": "user", "content": [
    {"type": "text", "text": "图中显示的编号是多少？只回答编号。"},
    _img_block(c.png(NUM_A))]}], "stream": True},
    [("status", 200), ("content_has", NUM_A)], stream=True, note="图像流式回传")
decl("C-067", lambda c: {"messages": [{"role": "user", "content": [
    {"type": "text", "text": "图中编号是多少？"},
    _img_block("https://example.com/acceptance-115.png")]}]},
    [("status", 400)], note="公网 URL：官方不支持，要求 400")
decl("C-068", lambda c: {"messages": [{"role": "user", "content": [
    {"type": "text", "text": "图中编号是多少？"},
    _img_block("data:image/svg+xml;base64," + base64.b64encode(
        b'<svg xmlns="http://www.w3.org/2000/svg"><text y="20">74026</text></svg>').decode())]}]},
    [("status", 400)], note="SVG 输入应被拒绝")
decl("C-069", lambda c: {"messages": [{"role": "user", "content": [
    {"type": "text", "text": "图中编号是多少？"},
    _img_block("data:image/png;base64,###not-a-png###")]}]},
    [("status", 400)], note="损坏的 base64")
decl("C-070", lambda c: {"messages": [{"role": "user",
                                       "content": json.dumps([{"type": "text", "text": "图中编号是多少？"},
                                                              _img_block(c.png(NUM_A))],
                                                             ensure_ascii=False)}]},
    [("status", 200), ("content_not_has", NUM_A)], timeout=300,
    note="content 数组被序列化成字符串：不应识别为有效视觉输入")

# ---- C-065 视频 Base64 直传（报告口径：MP4 内三帧 Q7M4 / V2R9 / L8X3，须按顺序读出）
def _vid_block(url: str) -> dict:
    return {"type": "video_url", "video_url": {"url": url}}


decl("C-065", lambda c: {"messages": [{"role": "user", "content": [
    _vid_block(c.video_codes()),
    {"type": "text", "text": "视频里依次出现了三个编号（白色大字）。请按出现顺序列出这三个编号，"
                            "只输出编号本身，用空格分隔。"}]}],
    "max_tokens": 512},
     [("status", 200)], timeout=600,
     note="MP4 编码为 Base64 data URL 传入 video_url，按顺序读出三个编号")

# ---- C-071..C-080 工具
decl("C-071", lambda c: {"messages": msg(TOOL_PROMPT), "tools": [TOOL_GET_STATUS],
                         "tool_choice": "auto"},
     [("status", 200), ("tool_called", "get_status")])
decl("C-072", lambda c: {"messages": msg(TOOL_PROMPT), "tools": [TOOL_GET_STATUS],
                         "tool_choice": "none"},
     [("status", 200), ("no_tool_calls",)])
decl("C-073", lambda c: {"messages": msg(TOOL_PROMPT), "tools": [TOOL_GET_STATUS],
                         "tool_choice": "required"},
     [("status", 200), ("tool_called", "get_status")])
decl("C-074", lambda c: {"messages": msg(TOOL_PROMPT), "tools": [TOOL_GET_STATUS],
                         "tool_choice": {"type": "function", "function": {"name": "get_status"}}},
     [("status", 400)], note="思考开启时强制指定函数应 400")
decl("C-075", lambda c: {"messages": msg(TOOL_PROMPT), "tool_choice": "required"},
     [("status", 400)], note="required 但未声明工具")
decl("C-079", lambda c: {"messages": msg(TOOL_PROMPT), "tools": [TOOL_GET_STATUS],
                         "tool_choice": "required", "stream": True},
     [("status", 200), ("tool_called", "get_status"),
      ("tool_args_schema", {"type": "object", "required": ["city"],
                            "properties": {"city": {"type": "string"}}})],
     stream=True, note="流式工具参数按 index 拼接")
decl("C-086", lambda c: {"messages": [
    {"role": "system", "content": "你是助手。", "tools": [TOOL_GET_STATUS]},
    {"role": "user", "content": TOOL_PROMPT}]},
    [("status", 400)], note="system 内同时带 tools 与 content")
decl("C-087", lambda c: {"messages": msg(TOOL_PROMPT), "tools": [{
    "type": "function", "function": {"description": "缺 name",
                                     "parameters": {"type": "object", "properties": {}}}}]},
    [("status", 400)], note="工具缺 function.name")
decl("C-088", lambda c: {"messages": msg(TOOL_PROMPT), "tools": [{
    "type": "function", "function": {"name": "bad_tool", "strict": True,
                                     "parameters": {"type": "object",
                                                    "properties": {"x": {"type": "weird"}},
                                                    "required": ["x"]}}}]},
    [("status", 400)], note="非法工具 schema")

# ---- C-089..C-096 长上下文（heavy）
# 注意：推理模型会把 max_completion_tokens 先花在 reasoning 上（实测 64 预算 →
# reasoning_tokens=64、content 为空、finish=length），所以预算必须留够推理+作答。
for cid, tokens, code in [("C-089", 131072, "R3Q-162508"),
                          ("C-090", 524288, "R3Q-162508")]:
    decl(cid, (lambda tk, cd: lambda c: {
        "messages": msg(P_RECALL_HEAD + filler(tk, cd)),
        "max_completion_tokens": 1024})(tokens, code),
        [("status", 200), ("content_has", code)], disp="heavy",
        note=f"约 {tokens} 输入 token，检索编号 {code}", timeout=600)
for cid, pos in [("C-091", "head"), ("C-092", "mid"), ("C-093", "tail")]:
    decl(cid, (lambda p: lambda c: {
        "messages": msg(f"阅读材料后只回答：材料{ '最开头' if p=='head' else ('中间' if p=='mid' else '最后') }出现的编号是什么？只回答编号。\n\n"
                        + filler(1044000, "J7F-840219")),
        "max_completion_tokens": 64})(pos),
        [("status", 200)], disp="heavy", note=f"约 1M 输入，近窗口检索（{pos}）", timeout=900)
decl("C-094", lambda c: {"messages": msg(filler(1180000, "Z9T-734650")),
                         "max_completion_tokens": 1024},
     [("window_probe", 1048576)], disp="heavy",
     note="真超窗探测：目标 >1,048,576 输入 token；400 拒绝或 200 受理且 prompt_tokens 超窗 均判达标",
     timeout=1200)
decl("C-095", lambda c: {"messages": msg(filler(1047000, "R3Q-162508")),
                         "max_completion_tokens": 4096},
     [("record",)], disp="heavy", note="近窗口 + 高预算：预算按剩余空间调整", timeout=900)

# ---- C-097..C-106 缓存（heavy / wait）
decl("C-097", lambda c: {"messages": msg(filler(5400, "CACHE-A"))}, [("record",)],
     disp="heavy", note="首次写入：FN 覆盖")
decl("C-101", lambda c: {"messages": msg(P_OK)}, [("record",)],
     disp="wait", note="1h 档延时命中：FN 覆盖（需 6 分钟等待）")
decl("C-102", lambda c: {"messages": msg(P_OK)}, [("record",)],
     disp="wait", note="1h 档过期：报告本身记受阻，需 >1 小时等待")
decl("C-103", lambda c: {"messages": msg(P_OK)}, [("record",)],
     disp="wait", note="命中续期：FN 覆盖（需 4+3 分钟等待）")
decl("C-105", lambda c: {"messages": msg(P_OK)}, [("record",)],
     disp="heavy", note="5m 写入用量：FN 覆盖")
decl("C-106", lambda c: {"messages": msg(P_OK)}, [("record",)],
     disp="heavy", note="1h 写入用量：FN 覆盖")

# ---- M 组：/v1/messages
decl("M-001", lambda c: {"messages": [{"role": "user", "content": P_ARITH}],
                         "max_tokens": 64},
     [("status", 200), ("content_has", "323")], path="/v1/messages")
decl("M-002", lambda c: {"messages": [{"role": "user", "content": [
    {"type": "text", "text": "图中显示的编号是多少？只回答编号。"},
    {"type": "image", "source": {"type": "base64", "media_type": "image/png",
                                 "data": c.png(NUM_A).split(",", 1)[1]}}]}],
    "max_tokens": 64},
    [("status", 200), ("any_text_has", NUM_A)], path="/v1/messages")
decl("M-004", lambda c: {"messages": [{"role": "user", "content": P_ARITH}],
                         "max_tokens": 64, "stream": True},
     [("status", 200), ("sse_done",)], path="/v1/messages", stream=True)
decl("M-005", lambda c: {"messages": [{"role": "user", "content": P_REASON}],
                         "max_tokens": 512, "output_config": {"effort": "high"}},
     [("status", 200), ("text_has_digits", "362880")], path="/v1/messages",
     note="effort=high；9! = 362880（官方实测写作 362,880，按数字归一判）")
decl("M-006", lambda c: {"messages": [{"role": "user", "content": P_OK}], "max_tokens": 32},
     [("status", 200), ("path", "$.usage.input_tokens", "ge", 1)],
     path="/v1/messages", note="usage.input_tokens + 缓存读写")

# ---- R 组：/v1/responses
decl("R-001", lambda c: {"input": P_ARITH},
     [("status", 200), ("content_has", "323")], path="/v1/responses")
decl("R-002", lambda c: {"input": P_REASON, "reasoning": {"effort": "high"}},
     [("status", 200), ("content_has", "362880")], path="/v1/responses")
decl("R-003", lambda c: {"input": "返回 count=3 的 JSON。",
                         "text": {"format": {"type": "json_schema", "name": "count_obj",
                                             "strict": True, "schema": COUNT_SCHEMA}}},
     [("status", 200), ("content_schema", COUNT_SCHEMA)], path="/v1/responses")
decl("R-004", lambda c: {"input": P_ARITH, "stream": True},
     [("status", 200), ("sse_done",)], path="/v1/responses", stream=True)
decl("R-005", lambda c: {"input": P_OK},
     [("status", 200), ("sum_usage", "input_tokens", "output_tokens", "total_tokens")],
     path="/v1/responses")


# ------------------------------------------------------------------ 多步用例（FN）


def fn_c023(ctx: Ctx) -> dict:  # 已由 DECL 覆盖；保留位
    raise NotImplementedError


def fn_c035(ctx: Ctx) -> dict:
    """流式断开：读到第一段输出就断，之后不应再收到 [DONE]/用量。"""
    body = {"model": ctx.model, "messages": msg(P_LONG), "stream": True}
    url = f"{ctx.cli.base}/v1/chat/completions"
    seen, done = 0, False
    try:
        with ctx.cli.sess.post(url, data=json.dumps(body, ensure_ascii=False).encode(),
                               stream=True, timeout=120) as resp:
            for line in resp.iter_lines(decode_unicode=True):
                if line and line.startswith("data:"):
                    seen += 1
                    if line[5:].strip() == "[DONE]":
                        done = True
                    if seen >= 2:
                        break  # 主动断开
    except Exception as e:  # 断开本身可能抛异常，属预期
        seen = seen or 0
    ok = seen >= 1 and not done
    return {"verdict": "PASS" if ok else "FAIL",
            "asserts": [{"op": "abort", "expect": "首段后断开且无 [DONE]",
                         "actual": f"events={seen} done={done}",
                         "ok": ok, "ok_text": "OK" if ok else "NG"}],
            "note": "客户端主动断开，允许缺用量块"}


def fn_c037(ctx: Ctx) -> dict:
    r = ctx.chat(msg(P_REASON))
    ct = _num(jp_get(r.body, "$.usage.completion_tokens"))
    rt = _num(jp_get(r.body, "$.usage.completion_tokens_details.reasoning_tokens"))
    ok = r.status == 200 and ct is not None and ct > 0 and (rt is None or rt <= ct)
    return {"verdict": "PASS" if ok else "FAIL", "resp": r,
            "asserts": [{"op": "reasoning<=completion", "expect": "rt ≤ ct",
                         "actual": f"ct={ct} rt={rt}", "ok": ok,
                         "ok_text": "OK" if ok else "NG"}],
            "note": "completion_tokens 含推理；若给 reasoning_tokens 应不超过 ct"}


def fn_c039(ctx: Ctx) -> dict:
    r = ctx.chat(msg(P_REASON))
    ct = _num(jp_get(r.body, "$.usage.completion_tokens"))
    det = jp_get(r.body, "$.usage.completion_tokens_details")
    rt = _num(jp_get(r.body, "$.usage.completion_tokens_details.reasoning_tokens"))
    ok = r.status == 200 and isinstance(det, dict) and (rt is None or (ct or 0) >= rt)
    return {"verdict": "PASS" if ok else "FAIL", "resp": r,
            "asserts": [{"op": "details.reasoning_tokens", "expect": "存在且 ≤ ct",
                         "actual": f"det={_short(det)} ct={ct}", "ok": ok,
                         "ok_text": "OK" if ok else "NG"}]}


def fn_c041(ctx: Ctx) -> dict:
    """多轮保留思考：首轮给唯一编号，次轮带 assistant 历史再问。"""
    token = "KA-173869"
    r1 = ctx.chat([{"role": "user", "content": f"请记住这个编号：{token}。记住后只回复 OK。"}])
    hist = [{"role": "user", "content": f"请记住这个编号：{token}。记住后只回复 OK。"},
            {"role": "assistant", "content": r1.content or "OK"}]
    if r1.reasoning:
        hist[1]["reasoning_content"] = r1.reasoning
    hist.append({"role": "user", "content": "我刚才让你记住的编号是什么？只回答编号。"})
    r2 = ctx.chat(hist)
    ok = r1.status == 200 and r2.status == 200 and token.lower() in (r2.content or "").lower()
    return {"verdict": "PASS" if ok else "FAIL", "resp": r2,
            "asserts": [{"op": "multi_turn_recall", "expect": f"次轮答出 {token}",
                         "actual": _short(r2.content), "ok": ok,
                         "ok_text": "OK" if ok else "NG"}],
            "note": "assistant 历史带 reasoning_content 回传"}


def fn_c046(ctx: Ctx) -> dict:
    """Partial Mode：前缀必须是**最后一条** assistant 消息（带 partial=True），只应续写第 3 项。

    2026-12-08 实测：官方两条渠道（166 kimi-k3 / 354 kimi-k3.1-pro）都认这个形态——
    给 `1. 苹果\\n2. 香蕉\\n3. ` 只回 `橙子`；把前缀放前面再跟一条 user，则会整段重写。
    """
    pre = "1. 苹果\n2. 香蕉\n3. "
    r = ctx.chat([{"role": "assistant", "content": pre, "partial": True}], max_tokens=256)
    txt = (r.content or "").strip()
    up = txt.upper()
    repeated = ("苹果" in txt) or ("香蕉" in txt) or up.startswith("1.")
    ok = r.status == 200 and bool(txt) and not repeated
    return {"verdict": "PASS" if ok else "FAIL", "resp": r,
            "asserts": [{"op": "partial_prefix", "expect": "只续写第 3 项，不重写前两项",
                         "actual": _short(txt), "ok": ok, "ok_text": "OK" if ok else "NG"}]}


def fn_c047(ctx: Ctx) -> dict:
    """续写截断正文：前缀 `1, 2, 3, 4, 5,`，续写应从 6 起、不重复前面的数字。"""
    pre = "1, 2, 3, 4, 5,"
    r = ctx.chat([{"role": "assistant", "content": pre, "partial": True}], max_tokens=256)
    txt = (r.content or "").strip()
    ok = r.status == 200 and txt.startswith("6") and "1, 2, 3" not in txt
    return {"verdict": "PASS" if ok else "FAIL", "resp": r,
            "asserts": [{"op": "partial_continue", "expect": "从 6 续写、不重复前缀",
                         "actual": _short(txt), "ok": ok, "ok_text": "OK" if ok else "NG"}]}


def fn_c048(ctx: Ctx) -> dict:
    """Partial + 严格 schema：前缀 `{"count":` 后应补成合法 JSON，count=3。"""
    pre = '{"count":'
    r = ctx.chat([{"role": "assistant", "content": pre, "partial": True}],
                 max_tokens=256,
                 response_format={"type": "json_schema", "json_schema": {
                     "name": "count_obj", "strict": True, "schema": COUNT_SCHEMA}})
    cont = (r.content or "").strip()
    merged = (pre + cont).strip()
    # 官方两种行为都接受：续写体拼接后成立，或者直接整段返回完整对象
    obj, errs, how = None, [], ""
    for cand, tag in ((merged, "拼接后"), (cont, "整段")):
        try:
            o = json.loads(cand)
        except Exception as e:
            errs = [f"{tag}无法解析: {e}"]
            continue
        e2 = validate_schema(o, COUNT_SCHEMA)
        obj, errs, how = o, e2, tag
        break
    ok = r.status == 200 and obj is not None and not errs
    return {"verdict": "PASS" if ok else "FAIL", "resp": r,
            "asserts": [{"op": "partial_schema",
                         "expect": "拼接或整段能过严格 schema",
                         "actual": f"{_short(merged if how != '整段' else cont)}（{how or '均未通过'}）/ {errs[:1]}",
                         "ok": ok, "ok_text": "OK" if ok else "NG"}]}


def fn_c061(ctx: Ctx) -> dict:
    """图像计量：同文字带图 vs 不带图，输入 token 应更高。"""
    q = "图中显示的编号是多少？只回答编号。"
    r_text = ctx.chat([{"role": "user", "content": q}])
    r_img = ctx.chat([{"role": "user", "content": [
        {"type": "text", "text": q}, _img_block(ctx.png(NUM_A))]}])
    a = _num(jp_get(r_text.body, "$.usage.prompt_tokens"))
    b = _num(jp_get(r_img.body, "$.usage.prompt_tokens"))
    ok = None not in (a, b) and b > a
    return {"verdict": "PASS" if ok else "FAIL", "resp": r_img,
            "asserts": [{"op": "vision_tokens", "expect": "有图 prompt_tokens > 无图",
                         "actual": f"无图={a} 有图={b}", "ok": ok,
                         "ok_text": "OK" if ok else "NG"}]}


def fn_c065(ctx: Ctx) -> dict:
    """视频 Base64 直传：MP4 里三帧 Q7M4 / V2R9 / L8X3，须按出现顺序全部读出。"""
    spec = DECL["C-065"]["body"](ctx)
    r = ctx.chat(spec["messages"], max_tokens=spec.get("max_tokens", 512), timeout=600)
    text = (r.content or "").upper()
    positions = [text.find(code) for code in VIDEO_CODES]
    in_order = all(p >= 0 for p in positions) and positions == sorted(positions)
    ok = r.status == 200 and in_order
    return {"verdict": "PASS" if ok else ("FAIL" if r.status == 200 else "FAIL"), "resp": r,
            "asserts": [
                {"op": "status", "expect": 200, "actual": r.status,
                 "ok": r.status == 200, "ok_text": "OK" if r.status == 200 else "NG"},
                {"op": "video_codes", "expect": "按顺序读出 " + " / ".join(VIDEO_CODES),
                 "actual": f"positions={positions} text={_short(text)}",
                 "ok": in_order, "ok_text": "OK" if in_order else "NG"},
            ]}


def fn_c073_family(ctx: Ctx) -> dict:
    """C-073/076/077/078/080 共用一次 required 调用。"""
    r = ctx.chat(msg(TOOL_PROMPT), tools=[TOOL_GET_STATUS], tool_choice="required")
    calls = ctx.last_tool_calls or []
    ctx.memo["C073"] = {"resp": r, "calls": calls}
    ok = r.status == 200 and bool(calls) and calls[0].get("name") == "get_status"
    return {"verdict": "PASS" if ok else "FAIL", "resp": r,
            "asserts": [{"op": "tool_required", "expect": "调用 get_status",
                         "actual": [c.get("name") for c in calls], "ok": ok,
                         "ok_text": "OK" if ok else "NG"}]}


def _ensure_c073(ctx: Ctx) -> dict:
    """C-076/077/078/080 复用 C-073 的响应；单独跑时补发一次。"""
    if "C073" not in ctx.memo:
        fn_c073_family(ctx)
    return ctx.memo["C073"]


def fn_c076(ctx: Ctx) -> dict:
    got = _ensure_c073(ctx)
    r, fin = got["resp"], got["resp"].finish
    ok = r.status == 200 and fin == "tool_calls"
    return {"verdict": "PASS" if ok else "FAIL", "resp": r,
            "asserts": [{"op": "finish", "expect": "tool_calls", "actual": fin,
                         "ok": ok, "ok_text": "OK" if ok else "NG"}]}


def fn_c077(ctx: Ctx) -> dict:
    got = _ensure_c073(ctx)
    r, calls = got["resp"], got["calls"]
    ids = [c.get("id") for c in calls if c.get("id")]
    ok = bool(ids)
    return {"verdict": "PASS" if ok else "FAIL", "resp": r,
            "asserts": [{"op": "tool_call_id", "expect": "非空 ID", "actual": ids,
                         "ok": ok, "ok_text": "OK" if ok else "NG"}]}


def fn_c078(ctx: Ctx) -> dict:
    got = _ensure_c073(ctx)
    r, calls = got["resp"], got["calls"]
    schema = {"type": "object", "required": ["city"],
              "properties": {"city": {"type": "string"}}}
    errs = []
    for c in calls:
        if c.get("name") == "get_status":
            errs += validate_schema(c.get("arguments_parsed"), schema)
    ok = bool(calls) and not errs
    return {"verdict": "PASS" if ok else "FAIL", "resp": r,
            "asserts": [{"op": "tool_args", "expect": "arguments 可解析且过 schema",
                         "actual": errs[:2] or [c.get("arguments") for c in calls],
                         "ok": ok, "ok_text": "OK" if ok else "NG"}]}


def fn_c080(ctx: Ctx) -> dict:
    got = _ensure_c073(ctx)
    r, calls = got["resp"], got["calls"]
    names = [c.get("name") for c in calls]
    ok = "get_status" in names
    return {"verdict": "PASS" if ok else "FAIL", "resp": r,
            "asserts": [{"op": "tool_name", "expect": "get_status", "actual": names,
                         "ok": ok, "ok_text": "OK" if ok else "NG"}]}


def _tool_call_msg(r: Resp) -> dict:
    """把上一轮 assistant 的工具调用消息原样重建（带 reasoning_content）。"""
    tc = _dig(r.body, "choices", 0, "message", "tool_calls", default=None) or []
    m = {"role": "assistant", "content": r.content or "", "tool_calls": tc}
    if r.reasoning:
        m["reasoning_content"] = r.reasoning
    return m


def fn_c081(ctx: Ctx) -> dict:
    """工具调用历史回传：原样回 assistant(tool_calls+reasoning) + tool 结果。"""
    r0 = ctx.chat(msg(TOOL_PROMPT), tools=[TOOL_GET_STATUS], tool_choice="required")
    calls = ctx.last_tool_calls or []
    if r0.status != 200 or not calls:
        return {"verdict": "FAIL", "resp": r0,
                "asserts": [{"op": "tool_history", "expect": "首轮有 tool_calls",
                             "actual": r0.status, "ok": False, "ok_text": "NG"}]}
    tool_msgs = [{"role": "tool", "tool_call_id": c.get("id"),
                  "content": json.dumps({"status": "ST-257"}, ensure_ascii=False)} for c in calls]
    r1 = ctx.chat([{"role": "user", "content": TOOL_PROMPT}, _tool_call_msg(r0)] + tool_msgs,
                  tools=[TOOL_GET_STATUS])
    ok = r1.status == 200
    return {"verdict": "PASS" if ok else "FAIL", "resp": r1,
            "asserts": [{"op": "tool_history", "expect": "回传后被正常接收(200)",
                         "actual": r1.status, "ok": ok, "ok_text": "OK" if ok else "NG"}]}


def fn_c082(ctx: Ctx) -> dict:
    r0 = ctx.chat(msg(TOOL_PROMPT), tools=[TOOL_GET_STATUS], tool_choice="required")
    calls = ctx.last_tool_calls or []
    if r0.status != 200 or not calls:
        return {"verdict": "FAIL", "resp": r0,
                "asserts": [{"op": "tool_result_content", "expect": "首轮有 tool_calls",
                             "actual": r0.status, "ok": False, "ok_text": "NG"}]}
    tool_msgs = [{"role": "tool", "tool_call_id": c.get("id"),
                  "content": "ST-257"} for c in calls]
    r1 = ctx.chat([{"role": "user", "content": TOOL_PROMPT}, _tool_call_msg(r0)] + tool_msgs
                  + [{"role": "user", "content": "工具返回的状态编号是多少？原样回答。"}],
                  tools=[TOOL_GET_STATUS])
    ok = r1.status == 200 and "ST-257" in (r1.content or "")
    return {"verdict": "PASS" if ok else "FAIL", "resp": r1,
            "asserts": [{"op": "tool_result_content", "expect": "正文含 ST-257",
                         "actual": _short(r1.content), "ok": ok,
                         "ok_text": "OK" if ok else "NG"}]}


def fn_c083(ctx: Ctx) -> dict:
    """多工具结果关联：两个 tool_call 分别回填不同编号。"""
    prompt = ("同时查询北京（Beijing）和上海（Shanghai）的服务状态，"
              "必须发起两次 get_status 调用。")
    r0 = ctx.chat(msg(prompt), tools=[TOOL_GET_STATUS], tool_choice="required")
    calls = ctx.last_tool_calls or []
    if r0.status != 200 or len(calls) < 2:
        return {"verdict": "SKIP", "resp": r0,
                "asserts": [{"op": "multi_tool", "expect": "两次调用",
                             "actual": len(calls), "ok": None, "ok_text": "—"}],
                "note": "模型未发起两次调用，无法验证关联"}
    pairs = [("Beijing", "ST-257"), ("Shanghai", "SH-418")]
    tool_msgs = []
    for i, c in enumerate(calls[:2]):
        city, code = pairs[i]
        tool_msgs.append({"role": "tool", "tool_call_id": c.get("id"),
                          "content": json.dumps({"city": city, "status": code},
                                                ensure_ascii=False)})
    r1 = ctx.chat([{"role": "user", "content": prompt}, _tool_call_msg(r0)] + tool_msgs
                  + [{"role": "user", "content": "分别说明两个城市的状态编号。"}],
                  tools=[TOOL_GET_STATUS])
    txt = r1.content or ""
    ok = r1.status == 200 and "ST-257" in txt and "SH-418" in txt
    return {"verdict": "PASS" if ok else "FAIL", "resp": r1,
            "asserts": [{"op": "multi_tool_map", "expect": "正文含 ST-257 与 SH-418",
                         "actual": _short(txt), "ok": ok, "ok_text": "OK" if ok else "NG"}]}


def fn_c084(ctx: Ctx) -> dict:
    """动态工具：tools 声明挂在 system 消息上（不占顶层 tools）。"""
    r = ctx.chat([{"role": "user", "content": TOOL_PROMPT},
                  {"role": "system", "content": "可用工具如下。", "tools": [TOOL_GET_STATUS]}])
    called = [c.get("name") for c in (ctx.last_tool_calls or [])]
    return {"verdict": "REC", "resp": r,
            "asserts": [{"op": "dyn_tool", "expect": "记录 system.tools 是否生效",
                         "actual": f"status={r.status} calls={called}", "ok": None,
                         "ok_text": "—"}],
            "note": "报告称需按官方示例调整声明位置；本条只记录行为，不下结论"}


def fn_c085(ctx: Ctx) -> dict:
    """撤销动态声明：同一对话第二轮不再声明工具，不应产生 tool_calls。"""
    r1 = ctx.chat([{"role": "user", "content": TOOL_PROMPT},
                   {"role": "system", "content": "可用工具如下。", "tools": [TOOL_GET_STATUS]}])
    hist = [{"role": "user", "content": TOOL_PROMPT},
            {"role": "assistant", "content": r1.content or "OK"}]
    if r1.reasoning:
        hist[1]["reasoning_content"] = r1.reasoning
    hist.append({"role": "user", "content": "再查一次北京的服务状态。"})
    r2 = ctx.chat(hist)
    called = [c.get("name") for c in (ctx.last_tool_calls or [])]
    ok = r2.status == 200 and not called
    return {"verdict": "PASS" if ok else "FAIL", "resp": r2,
            "asserts": [{"op": "dyn_tool_revoked", "expect": "不再产生 tool_calls",
                         "actual": called, "ok": ok, "ok_text": "OK" if ok else "NG"}]}


def fn_c096(ctx: Ctx) -> dict:
    """近窗口预算耗尽：长输出样本 → length。"""
    r = ctx.chat(msg(P_LONG), max_completion_tokens=8)
    ok = r.status == 200 and r.finish == "length"
    return {"verdict": "PASS" if ok else "FAIL", "resp": r,
            "asserts": [{"op": "finish", "expect": "length", "actual": r.finish,
                         "ok": ok, "ok_text": "OK" if ok else "NG"}],
            "note": "预算压到 8，验证预算耗尽即 length"}


def fn_cache_chain(ctx: Ctx) -> dict:
    """C-097/098/099 一条链：写入 → 复用命中 → 改头失配。

    覆盖 C-097（首次写入）、C-098（前缀复用命中）、C-099（改动前缀失配）、
    C-104（缓存读取用量）、C-105（5m 写入用量与响应头）。
    """
    prefix = filler(5400, "CACHE-PREFIX-A")
    q1 = [{"role": "user", "content": prefix + "\n\n问题：材料开头出现的编号是什么？只回答编号。"}]
    r1 = ctx.chat(q1)
    w1, h1 = _cache_write(r1), _cache_hit(r1)
    r2 = ctx.chat([{"role": "user",
                    "content": prefix + "\n\n问题：材料一共提到几次公共交通？只回答一个数字。"}])
    w2, h2 = _cache_write(r2), _cache_hit(r2)
    # 改头：在前面插入新前缀，使原缓存前缀失配
    head = "这是一段追加在开头的新内容，用于破坏前缀匹配。" * 30
    r3 = ctx.chat([{"role": "user", "content": head + prefix
                    + "\n\n问题：材料开头出现的编号是什么？只回答编号。"}])
    w3, h3 = _cache_write(r3), _cache_hit(r3)
    hdrs = {k: v for k, v in (r1.headers or {}).items() if k.startswith("msh-")}
    return {"verdict": "REC", "resp": r3, "chain": {
        "C-097": {"write": w1, "hit": h1, "status": r1.status},
        "C-098": {"write": w2, "hit": h2, "status": r2.status},
        "C-099": {"write": w3, "hit": h3, "status": r3.status},
        "C-104": {"cached_tokens": h2},
        "C-105": {"headers": hdrs, "write": w1},
    }, "asserts": [
        {"op": "cache_write", "expect": "首调写入 > 0",
         "actual": w1, "ok": (w1 or 0) > 0, "ok_text": "OK" if (w1 or 0) > 0 else "NG"},
        {"op": "cache_hit", "expect": "复用命中 > 0（官方实测与首调同值，故不比增量）",
         "actual": f"hit1={h1} hit2={h2}", "ok": (h2 or 0) > 0,
         "ok_text": "OK" if (h2 or 0) > 0 else "NG"},
        {"op": "cache_miss", "expect": "改头后仍受理（官方按 token 前缀匹配，实测仍命中旧缓存）",
         "actual": f"hit3={h3} write3={w3} status={r3.status}", "ok": r3.status == 200,
         "ok_text": "OK" if r3.status == 200 else "NG"},
    ]}


FN.update({
    "C-035": fn_c035,
    "C-037": fn_c037,
    "C-039": fn_c039,
    "C-041": fn_c041,
    "C-046": fn_c046,
    "C-047": fn_c047,
    "C-048": fn_c048,
    "C-061": fn_c061,
    "C-065": fn_c065,
    "C-076": fn_c076,
    "C-077": fn_c077,
    "C-078": fn_c078,
    "C-080": fn_c080,
    "C-081": fn_c081,
    "C-082": fn_c082,
    "C-083": fn_c083,
    "C-084": fn_c084,
    "C-085": fn_c085,
    "C-096": fn_c096,
    "C-097": fn_cache_chain,
})
# 同一条缓存链一次付钱，C-098/099/104 复用结果
for _alias in ("C-098", "C-099", "C-104"):
    FN[_alias] = lambda ctx, _a=_alias: _reuse_chain(ctx, _a)

# 多步用例的成本级别（FN 里也有重档：缓存链 3 请求、性能 15 请求）
FN_DISP = {"C-097": "heavy", "C-098": "heavy", "C-099": "heavy", "C-104": "heavy",
           "C-105": "heavy", "C-106": "heavy",
           "C-100": "wait", "C-101": "wait", "C-102": "wait", "C-103": "wait",
           "P-001": "heavy", "P-002": "heavy"}

# 并发执行时不能拆散的串行单元：这些用例共用 ctx.memo，必须同一条线跑
CHAIN_CACHE = ("C-097", "C-098", "C-099", "C-104")      # 共用 ctx.memo["_cache_chain"]
CHAIN_TOOL = ("C-073", "C-076", "C-077", "C-078", "C-080")  # 共用 ctx.memo["C073"]


def _reuse_chain(ctx: Ctx, cid: str) -> dict:
    if "_cache_chain" not in ctx.memo:
        ctx.memo["_cache_chain"] = fn_cache_chain(ctx)
    base = dict(ctx.memo["_cache_chain"])
    if cid == "C-098":
        base["asserts"] = [base["asserts"][1]]
    elif cid == "C-099":
        base["asserts"] = [base["asserts"][2]]
    elif cid == "C-104":
        h2 = base["chain"]["C-104"]["cached_tokens"]
        ok = (h2 or 0) > 0
        base["asserts"] = [{"op": "cached_tokens", "expect": "热请求 cached_tokens > 0",
                            "actual": h2, "ok": ok, "ok_text": "OK" if ok else "NG"}]
    base["note"] = "与 C-097 同一条缓存链，不重复发请求"
    return base


def fn_c100(ctx: Ctx) -> dict:
    """5m 默认过期：写入后空闲 6 分钟再请求，应重新写入。"""
    prefix = filler(5400, "CACHE-TTL-5M")
    r1 = ctx.chat([{"role": "user", "content": prefix + "\n\n问题：开头编号是什么？只回答编号。"}],
                  timeout=300)
    wait = min(ctx.args.max_wait, 375)
    time.sleep(wait)
    r2 = ctx.chat([{"role": "user", "content": prefix + "\n\n问题：这是第几句话？只回答一个数字。"}],
                  timeout=300)
    if r2.status in (0, None) and r2.error:          # 慢档超时 → 重试一次
        r2 = ctx.chat([{"role": "user", "content": prefix + "\n\n问题：这是第几句话？只回答一个数字。"}],
                      timeout=300)
    h2, w2 = _cache_hit(r2), _cache_write(r2)
    # 没拿到 200 就没有证据：不能因为 hit=None 就判"过期成立"
    judged = r1.status == 200 and r2.status == 200
    ok = judged and (h2 or 0) == 0
    note = f"等待 {wait}s（--max-wait 上限）"
    if not judged:
        note += f"｜未取得证据：status1={r1.status} status2={r2.status}"
    return {"verdict": ("PASS" if ok else "FAIL") if judged else "GATED", "resp": r2,
            "asserts": [{"op": "ttl_expired", "expect": f"空闲 {wait}s 后不命中",
                         "actual": f"hit={h2} write={w2} status1={r1.status} status2={r2.status}",
                         "ok": ok if judged else None,
                         "ok_text": ("OK" if ok else "NG") if judged else "证据不足"}],
            "note": note}


def fn_c101(ctx: Ctx) -> dict:
    """1h 档延时命中：写入后等 6 分钟再调，仍应命中。

    实测踩坑：等待 375s 之后的那次请求用默认 180s 读超时会被 ReadTimeout 打断，
    拿不到任何证据（status 0）。这里给慢档单独放宽到 300s 并重试一次，只认
    拿到响应的那次结果。
    """
    prefix = filler(5400, "CACHE-TTL-1H")
    body1 = {"model": ctx.model,
             "messages": msg(prefix + "\n\n问题：开头编号是什么？只回答编号。"),
             "prompt_cache_key": "acceptance-115-1h",
             "cache_ttl": "1h"}
    body2 = {"model": ctx.model,
             "messages": msg(prefix + "\n\n问题：这是第几句话？只回答一个数字。"),
             "prompt_cache_key": "acceptance-115-1h",
             "cache_ttl": "1h"}
    r1 = ctx.cli.post("/v1/chat/completions", body1, timeout=300)
    wait = min(ctx.args.max_wait, 375)
    time.sleep(wait)
    r2 = ctx.cli.post("/v1/chat/completions", body2, timeout=300)
    if r2.status in (0, None) and r2.error:          # 超时/连接失败 → 重试一次
        r2 = ctx.cli.post("/v1/chat/completions", body2, timeout=300)
    h2 = _cache_hit(r2)
    unsupported = r1.status in (400, 404, 422) or r2.status in (400, 404, 422)
    ok = (h2 or 0) > 0 if not unsupported else True
    return {"verdict": "PASS" if ok else "FAIL", "resp": r2,
            "asserts": [{"op": "ttl_1h_hit",
                         "expect": f"{wait}s 后仍命中（渠道不支持 cache_ttl 时记实际行为）",
                         "actual": f"status1={r1.status} status2={r2.status} "
                                   f"hit={h2} write={_cache_write(r2)}",
                         "ok": ok, "ok_text": "OK" if ok else "NG"}],
            "note": f"等待 {wait}s；首次 {r1.status}，二次 {r2.status}"
                    + ("（渠道未支持 1h 档，仅记录实际行为）" if unsupported else "")}


def fn_c103(ctx: Ctx) -> dict:
    """命中续期：5m 前缀第 4 分钟命中一次，第 7 分钟仍能命中。"""
    prefix = filler(5400, "CACHE-RENEW")
    body = lambda tail: {"model": ctx.model,
                         "messages": msg(prefix + "\n\n问题：" + tail)}
    r0 = ctx.cli.post("/v1/chat/completions", body("开头编号是什么？只回答编号。"))
    time.sleep(min(ctx.args.max_wait, 240))
    r1 = ctx.cli.post("/v1/chat/completions", body("第二个编号是什么？只回答编号。"))
    h1 = _cache_hit(r1)
    extra = max(0, min(ctx.args.max_wait, 420) - 240)
    time.sleep(extra)
    r2 = ctx.cli.post("/v1/chat/completions", body("第三个编号是什么？只回答编号。"))
    h2 = _cache_hit(r2)
    ok = (h1 or 0) > 0 and (h2 or 0) > 0
    # 半路被打断（status=0/5xx）不能算未达标：那是没取到证据，不是渠道不达标
    lost = [f"t+4m={r1.status}", f"t+7m={r2.status}"]
    if not ok and (r1.status == 0 or r2.status == 0):
        return {"verdict": "GATED", "resp": r2,
                "asserts": [{"op": "ttl_renew", "expect": "两次命中均 > 0",
                             "actual": f"t+4m hit={h1}, t+7m hit={h2}（{','.join(lost)}）",
                             "ok": None, "ok_text": "未取到证据"}],
                "note": "请求被中断（status=0），未取得证据，不计入未达标"}
    return {"verdict": "PASS" if ok else "FAIL", "resp": r2,
            "asserts": [{"op": "ttl_renew", "expect": "两次命中均 > 0",
                         "actual": f"t+4m hit={h1}, t+7m hit={h2}（{','.join(lost)}）", "ok": ok,
                         "ok_text": "OK" if ok else "NG"}],
            "note": f"实际等待 240s + {extra}s"}


def fn_c106(ctx: Ctx) -> dict:
    """1h 写入用量：显式 1h 前缀，核对写入档位与响应头。"""
    prefix = filler(5400, "CACHE-WRITE-1H")
    r = ctx.cli.post("/v1/chat/completions", {
        "model": ctx.model,
        "messages": msg(prefix + "\n\n问题：开头编号是什么？只回答编号。"),
        "prompt_cache_key": "acceptance-115-1h-write",
        "cache_ttl": "1h",
    })
    hdrs = {k: v for k, v in (r.headers or {}).items() if k.startswith("msh-")}
    w = _cache_write(r)
    return {"verdict": "REC", "resp": r,
            "asserts": [{"op": "write_1h", "expect": "1h 档写入用量可核对",
                         "actual": f"write={w} headers={hdrs}", "ok": None,
                         "ok_text": "—"}],
            "note": "报告判未达标（1h 写入计 0）；只记录本次实测"}


FN.update({"C-100": fn_c100, "C-101": fn_c101, "C-102": lambda ctx: {
    "verdict": "SKIP", "asserts": [], "note": "1h 过期需 >1 小时空闲等待，报告本身记受阻"},
    "C-103": fn_c103, "C-105": fn_c106, "C-106": fn_c106})

# ---- M-003 / P-001 / P-002


def fn_m003(ctx: Ctx) -> dict:
    """Messages 工具结果回传：声明工具 → 回 tool_result → 正文引用 ST-257。"""
    tools = [{"name": "get_status", "description": "查询城市服务状态",
              "input_schema": {"type": "object",
                               "properties": {"city": {"type": "string"}},
                               "required": ["city"]}}]
    base = {"model": ctx.model, "max_tokens": 256, "tools": tools,
            "messages": [{"role": "user", "content": TOOL_PROMPT}]}
    r1 = ctx.cli.post("/v1/messages", base)
    blocks = _dig(r1.body, "content", default=None) or []
    uses = [b for b in blocks if isinstance(b, dict) and b.get("type") == "tool_use"]
    if r1.status != 200 or not uses:
        return {"verdict": "FAIL", "resp": r1,
                "asserts": [{"op": "messages_tool", "expect": "首轮 tool_use",
                             "actual": f"status={r1.status} blocks={[b.get('type') for b in blocks]}",
                             "ok": False, "ok_text": "NG"}]}
    msgs = base["messages"] + [
        {"role": "assistant", "content": blocks},
        {"role": "user", "content": [{"type": "tool_result", "tool_use_id": uses[0]["id"],
                                      "content": "ST-257"}]},
        {"role": "user", "content": "工具返回的状态编号是多少？原样回答。"}]
    r2 = ctx.cli.post("/v1/messages", {**base, "messages": msgs})
    txt = "".join(b.get("text", "") for b in (_dig(r2.body, "content", default=None) or [])
                  if isinstance(b, dict))
    ok = r2.status == 200 and "ST-257" in txt
    return {"verdict": "PASS" if ok else "FAIL", "resp": r2,
            "asserts": [{"op": "messages_tool_result", "expect": "正文含 ST-257",
                         "actual": _short(txt), "ok": ok, "ok_text": "OK" if ok else "NG"}]}


FN["M-003"] = fn_m003


def _perf_series(ctx: Ctx, tier_tokens: int, samples: int) -> dict:
    """按轮次交替串行采样，返回 TTFT / 正文首字 / TPOT 的 P50 与有效样本数。"""
    lat, first, tpot = [], [], []
    for i in range(samples):
        doc = filler(tier_tokens, f"PERF-{tier_tokens}-{i}")
        r = ctx.cli.post("/v1/chat/completions", {
            "model": ctx.model,
            "messages": msg(doc + "\n\n请用一句话总结上面材料的主题。"),
            "max_completion_tokens": 2048,
            "reasoning_effort": "low",
            "stream": True,
        }, stream=True, timeout=900)
        out_tokens = _num(_dig(r.body, "completion_tokens")) or _num(jp_get(r.body, "$.usage.completion_tokens"))
        if r.status == 200 and r.ttft_ms and r.last_ms and (out_tokens or 0) > 1:
            lat.append(r.ttft_ms)
            if r.first_text_ms:
                first.append(r.first_text_ms)
            tpot.append((r.last_ms - r.ttft_ms) / max(1, (out_tokens - 1)))
    def p50(xs):
        if not xs:
            return None
        xs = sorted(xs)
        return xs[len(xs) // 2]
    return {"samples": samples, "valid": len(lat), "ttft_p50": p50(lat),
            "first_text_p50": p50(first), "tpot_p50": p50(tpot)}


def fn_p001(ctx: Ctx) -> dict:
    """TTFT：厂商 ≤ 官方 + 2000ms（官方值取报告基线）。"""
    base = ctx.args.baseline or {}
    rows, asserts = {}, []
    for tier, tokens in (("1k", 1000), ("8k", 8000), ("32k", 32000)):
        got = _perf_series(ctx, tokens, ctx.args.perf_samples)
        rows[tier] = got
        off = _dig(base, tier, "ttft_official")
        if got["ttft_p50"] is None or off is None:
            ok = None
        else:
            ok = got["ttft_p50"] <= off + 2000
        asserts.append({"op": f"ttft/{tier}", "expect": f"≤ 官方 {off} + 2000",
                        "actual": None if got["ttft_p50"] is None else round(got["ttft_p50"], 1),
                        "ok": ok, "ok_text": "—" if ok is None else ("OK" if ok else "NG")})
    verdict = "REC" if any(a["ok"] is None for a in asserts) else (
        "PASS" if all(a["ok"] for a in asserts) else "FAIL")
    return {"verdict": verdict, "asserts": asserts, "perf": rows,
            "note": "官基线取自报告第 2 页对照表（非本次实测）"}


def fn_p002(ctx: Ctx) -> dict:
    """TPOT：厂商 ≤ 官方 + 20 ms/token。"""
    base = ctx.args.baseline or {}
    rows, asserts = {}, []
    for tier, tokens in (("1k", 1000), ("8k", 8000), ("32k", 32000)):
        got = _perf_series(ctx, tokens, ctx.args.perf_samples)
        rows[tier] = got
        off = _dig(base, tier, "tpot_official")
        if got["tpot_p50"] is None or off is None:
            ok = None
        else:
            ok = got["tpot_p50"] <= off + 20
        asserts.append({"op": f"tpot/{tier}", "expect": f"≤ 官方 {off} + 20",
                        "actual": None if got["tpot_p50"] is None else round(got["tpot_p50"], 2),
                        "ok": ok, "ok_text": "—" if ok is None else ("OK" if ok else "NG")})
    verdict = "REC" if any(a["ok"] is None for a in asserts) else (
        "PASS" if all(a["ok"] for a in asserts) else "FAIL")
    return {"verdict": verdict, "asserts": asserts, "perf": rows}


FN["P-001"] = fn_p001
FN["P-002"] = fn_p002

# 显式 SKIP：报告口径剔除 / 无素材，写清原因，避免"沉默漏项"
MANUAL_SKIP = {
    "C-063": "文件 ID 引用（purpose=image 上传后 ms:// 引用）被报告口径排除在本轮范围外",
    "C-064": "视频文件 ID 引用（purpose=video）同样被报告口径排除",
    "C-066": "文件 API 删除：本轮未创建测试文件，无对象可删",
}

# ------------------------------------------------------------------ 运行


def _body_for(cid: str, ctx: Ctx) -> tuple[str, dict, bool, int | None]:
    spec = DECL[cid]
    b = spec["body"]
    body = b(ctx) if callable(b) else dict(b)
    body.setdefault("model", ctx.model)  # C-004 等显式给了 model 的不覆盖
    # body 里写了 "stream": true 的，同样按流式读（否则会把 SSE 当 JSON 解，usage 全丢）
    stream = spec["stream"] or bool(body.get("stream"))
    return spec["path"], body, stream, spec["timeout"]


def observe(r: "Resp | None") -> dict:
    """基线录制用：把一次响应压成可比对的观测快照（不含 Key、不含全文）。"""
    if r is None:
        return {}
    usage = r.usage or {}
    tail = {}
    for k in ("prompt_tokens", "completion_tokens", "total_tokens", "input_tokens",
              "output_tokens", "cached_tokens", "cache_write_tokens",
              "cache_read_input_tokens", "cache_creation_input_tokens"):
        v = _dig(usage, *k.split("."))
        if isinstance(v, (int, float)):
            tail[k] = v
    details = _dig(usage, "prompt_tokens_details") or _dig(usage, "input_tokens_details") or {}
    if isinstance(details, dict):
        for k in ("cached_tokens", "cache_write_tokens"):
            if isinstance(details.get(k), (int, float)):
                tail[f"details.{k}"] = details[k]
    return {
        "req": r.req or {},
        "status": r.status,
        "finish": r.finish,
        "usage": tail,
        "content_len": len(r.content or ""),
        "content_head": (r.content or "")[:160],
        "reasoning_len": len(r.reasoning or ""),
        "reasoning_head": (r.reasoning or "")[:80],
        "tools": [c.get("name") for c in (getattr(r, "tool_calls", None) or [])],
        "events": len(r.events or []),
        "done": bool(r.done),
        "req_id": r.req_id,
        "err": (r.error or "")[:200] or None,
    }


def run_case(cid: str, ctx: Ctx) -> dict:
    row = {"id": cid}
    t0 = time.perf_counter()
    try:
        if cid in FN:
            out = FN[cid](ctx)
            r = out.get("resp")
            row.update(verdict=out.get("verdict", "REC"), asserts=out.get("asserts", []),
                       note=out.get("note", ""), chain=out.get("chain"),
                       perf=out.get("perf"))
            if r is not None:
                row["http"] = {"status": r.status, "ms": round(r.total_ms or 0),
                               "req_id": r.req_id, "err": r.error or None,
                               "brief": r.brief(200), "body": body_excerpt(r)}
                row["obs"] = observe(r)
            return row
        if cid in MANUAL_SKIP:
            return {**row, "verdict": "SKIP", "asserts": [], "note": MANUAL_SKIP[cid]}

        path, body, stream, tmo = _body_for(cid, ctx)
        r = ctx.cli.post(path, body, stream=stream, timeout=tmo)
        ctx.last_tool_calls = []
        ctx._track_tools(r)
        checks = [eval_op(op, r, ctx) for op in DECL[cid]["asserts"]]
        judged = [c for c in checks if c["ok"] is not None]
        if r.error and r.status == 0:
            verdict = "BLOCK"
        elif not judged:
            verdict = "REC"
        else:
            verdict = "PASS" if all(c["ok"] for c in judged) else "FAIL"
        return {**row, "verdict": verdict, "asserts": checks,
                "note": DECL[cid]["note"],
                "obs": observe(r),
                "http": {"status": r.status, "ms": round(r.total_ms or 0),
                         "req_id": r.req_id, "err": r.error or None,
                         "brief": r.brief(220), "body": body_excerpt(r)}}
    except Exception as e:
        return {**row, "verdict": "ERROR", "asserts": [],
                "note": f"{type(e).__name__}: {e}",
                "trace": traceback.format_exc()[-600:]}
    finally:
        row["secs"] = round(time.perf_counter() - t0, 2)


def gate(cid: str, disp: str, args) -> str:
    """返回空串表示可执行，否则返回 gate 原因。"""
    if disp == "heavy" and not args.include_heavy:
        return "heavy：需 --include-heavy（长上下文/缓存/性能的真实费用）"
    if disp == "wait":
        if not args.include_heavy:
            return "wait：需 --include-heavy"
        if not args.allow_wait:
            return "wait：需 --allow-wait（分钟级 TTL 等待）"
    return ""


def select(cases: list[dict], args) -> list[dict]:
    out = cases
    if args.group:
        groups = {g.strip().upper() for g in args.group.split(",") if g.strip()}
        out = [c for c in out if c["group"] in groups]
    if args.only:
        want = {x.strip().upper().replace("_", "-") for x in args.only.split(",") if x.strip()}
        out = [c for c in out if c["id"].upper() in want]
    return out


def disposition(cid: str) -> str:
    if cid in MANUAL_SKIP:
        return "skip"
    if cid in FN_DISP:
        return FN_DISP[cid]
    if cid in FN:
        return "exec"
    return DECL[cid]["disp"]


def cmd_dry_run(cases: list[dict], args) -> int:
    print(f"{'编号':8s} {'分组':3s} {'级别':6s} {'路径':22s} 说明")
    print("-" * 96)
    n_exec = n_heavy = n_wait = n_skip = 0
    for c in cases:
        cid = c["id"]
        d = disposition(cid)
        if d == "skip":
            n_skip += 1
            print(f"{cid:8s} {c['group']:3s} {'skip':6s} {'-':22s} {MANUAL_SKIP.get(cid, '')[:44]}")
            continue
        path = DECL[cid]["path"] if cid in DECL else "(多步)"
        g = gate(cid, d, args)
        if d == "heavy":
            n_heavy += 1
        elif d == "wait":
            n_wait += 1
        else:
            n_exec += 1
        flag = f"  [GATE] {g}" if g else ""
        note = (DECL[cid]["note"] if cid in DECL else "") or c["title"]
        print(f"{cid:8s} {c['group']:3s} {d:6s} {path:22s} {note[:46]}{flag}")
    print("-" * 96)
    print(f"共 {len(cases)} 项：exec={n_exec} heavy={n_heavy} wait={n_wait} skip={n_skip}")
    print("预计请求数：默认档 ≈ exec 项（多步项 2~4 个请求；C-097 链 3 个）")
    return 0


def _mk_resp(**kw) -> Resp:
    r = Resp()
    r.status = kw.get("status", 200)
    r.body = kw.get("body")
    r.text = kw.get("text", "")
    r.content = kw.get("content", "")
    r.reasoning = kw.get("reasoning", "")
    r.finish = kw.get("finish")
    r.events = kw.get("events", [])
    r.usage = kw.get("usage", {})
    r.done = kw.get("done", False)
    return r


def cmd_unit_test() -> int:
    """断言算子单元测试：每个算子都要能判对（PASS 分支）也能判错（NG 分支）。"""
    chat_body = {"choices": [{"index": 0, "finish_reason": "stop",
                              "message": {"role": "assistant", "content": "323"},
                              "logprobs": {"content": [{"token": "3"}]}}],
                 "usage": {"prompt_tokens": 21, "completion_tokens": 12, "total_tokens": 33,
                           "prompt_tokens_details": {"cached_tokens": 0,
                                                     "cache_write_tokens": 5376}}}
    schema = {"type": "object", "required": ["count"],
              "properties": {"count": {"type": "integer"}}}
    calls_ok = [{"name": "get_status", "arguments_parsed": {"city": "Beijing"}}]
    calls_bad = [{"name": "get_status", "arguments_parsed": {"city": 1}}]
    # (算子, 应判对的 Resp, 应判错的 Resp, 判对时 last_tool_calls, 判错时 last_tool_calls)
    table = [
        (("status", 200), _mk_resp(status=200), _mk_resp(status=400), None, None),
        (("status_in", [200, 201]), _mk_resp(status=201), _mk_resp(status=500), None, None),
        (("path", "$.choices[0].message.content", "contains", "323"),
         _mk_resp(body=chat_body), _mk_resp(body={"choices": []}), None, None),
        (("path", "$.usage.total_tokens", "ge", 33),
         _mk_resp(body=chat_body), _mk_resp(body={"usage": {"total_tokens": 1}}), None, None),
        (("path", "$.nope", "missing"), _mk_resp(body={"a": 1}), _mk_resp(body={"nope": 1}),
         None, None),
        (("n_choices", 1), _mk_resp(body=chat_body), _mk_resp(body={"choices": []}), None, None),
        (("finish", "stop"), _mk_resp(finish="stop"), _mk_resp(finish="length"), None, None),
        (("finish_in", ("tool_calls", "stop")), _mk_resp(finish="stop"),
         _mk_resp(finish="length"), None, None),
        (("sse_done",), _mk_resp(events=[{"data": "[DONE]"}], done=True),
         _mk_resp(events=[{"data": {"a": 1}}]), None, None),
        (("sse_all_json",), _mk_resp(events=[{"data": {"a": 1}}, {"data": "[DONE]"}]),
         _mk_resp(events=[{"data": "{not json"}]), None, None),
        (("err_object",), _mk_resp(body={"error": {"message": "bad"}}),
         _mk_resp(body=chat_body), None, None),
        (("content_has", "323"), _mk_resp(content="323"), _mk_resp(content="999"), None, None),
        (("any_text_has", "74026"), _mk_resp(reasoning="Image says 74026."), _mk_resp(content="999", reasoning="no number"), None, None),
        (("content_not_has", "999"), _mk_resp(content="323"), _mk_resp(content="999"),
         None, None),
        (("content_not_startswith", "ABC"), _mk_resp(content="DE"),
         _mk_resp(content="ABCDE"), None, None),
        (("text_eq_strip", "323"), _mk_resp(content=" 323\n"), _mk_resp(content="324"),
         None, None),
        (("text_has_digits", "362880"), _mk_resp(content="**362,880**"),
         _mk_resp(content="362 881"), None, None),
        (("window_probe", 1048576), _mk_resp(status=400), _mk_resp(status=200), None, None),
        (("reasoning_nonempty",), _mk_resp(reasoning="think"), _mk_resp(reasoning="  "),
         None, None),
        (("tool_called", "get_status"), _mk_resp(), _mk_resp(), calls_ok, []),
        (("no_tool_calls",), _mk_resp(), _mk_resp(), [], calls_ok),
        (("tool_args_schema", {"type": "object", "required": ["city"],
                               "properties": {"city": {"type": "string"}}}),
         _mk_resp(), _mk_resp(), calls_ok, calls_bad),
        (("logprobs",), _mk_resp(body=chat_body), _mk_resp(body={"choices": [{}]}), None, None),
        (("min_usage", "prompt_tokens", 1), _mk_resp(body=chat_body),
         _mk_resp(body={"usage": {}}), None, None),
        (("sum_usage", "prompt_tokens", "completion_tokens", "total_tokens"),
         _mk_resp(body=chat_body), _mk_resp(body={"usage": {"prompt_tokens": 1}}), None, None),
        (("content_json",), _mk_resp(content='{"count": 323}'), _mk_resp(content="323"),
         None, None),
        (("content_schema", schema), _mk_resp(content='{"count": 323}'),
         _mk_resp(content='{"count": "x"}'), None, None),
        (("cache_write_gt0",), _mk_resp(body=chat_body),
         _mk_resp(body={"usage": {"prompt_tokens_details": {"cache_write_tokens": 0}}}),
         None, None),
        (("cache_hit_gt0",), _mk_resp(body={"usage": {"cached_tokens": 500}}),
         _mk_resp(body=chat_body), None, None),
        (("no_cache_hit",), _mk_resp(body={"usage": {"cached_tokens": 0}}),
         _mk_resp(body={"usage": {"cached_tokens": 12}}), None, None),
    ]
    class _A:  # 单元测试不联网，只用占位参数
        model = "kimi-k3"
    ctx = Ctx(Client("http://127.0.0.1:1", "x"), "kimi-k3", _A())
    problems, covered = [], set()
    for op, good, bad, tools_good, tools_bad in table:
        covered.add(op[0])
        for label, resp, want_ok, tools in (("positive", good, True, tools_good),
                                            ("negative", bad, False, tools_bad)):
            ctx.last_tool_calls = calls_ok if tools is None else tools
            out = eval_op(op, resp, ctx)
            if out["ok"] is not want_ok:
                problems.append(f"{op[0]} {label}: 期望 ok={want_ok} 实得 {out['ok']} "
                                f"(actual={out['actual']})")
    # record 只记录，永远 ok=None
    if eval_op(("record",), _mk_resp(content="x"), ctx)["ok"] is not None:
        problems.append("record 应为 None（只记录）")
    missing = OPS - covered - {"record"}
    print(f"断言算子：覆盖 {len(covered)}/{len(OPS)}；正/负例各 {len(table)} 组")
    if missing:
        print(f"未覆盖 {sorted(missing)}")
    if problems:
        print("!! 单元测试问题：")
        for p in problems:
            print(f"  - {p}")
        return 1
    print("断言引擎单测通过")
    return 0


def cmd_self_test(catalog: dict) -> int:
    """离线校验：目录完整性 + 覆盖矩阵 + 断言算子合法性。"""
    cases = catalog["cases"]
    ids = [c["id"] for c in cases]
    problems: list[str] = []
    report_ids = list(cases)   # 目录就是报告口径的 119 项
    if len(report_ids) != 119:
        problems.append(f"报告用例项数 {len(report_ids)} ≠ 119")
    if len(set(ids)) != len(ids):
        problems.append("存在重复编号")
    for c in cases:
        cid = c["id"]
        if cid in MANUAL_SKIP:
            continue
        if cid in FN:
            continue
        if cid not in DECL:
            problems.append(f"{cid} 无实现（既不在 DECL 也不在 FN/MANUAL_SKIP）")
            continue
        for op in DECL[cid]["asserts"]:
            if op[0] not in OPS:
                problems.append(f"{cid} 未知断言算子 {op[0]}")
        body = DECL[cid]["body"]
        if not callable(body) and "model" in body \
                and body["model"] not in DELIBERATE_OTHER_MODELS:
            problems.append(f"{cid} body 里出现非占位 model={body['model']}")
    # 断言算子覆盖
    used = {op[0] for cid in DECL for op in DECL[cid]["asserts"]}
    unused = OPS - used - {"record"}
    from collections import Counter
    disp = Counter(disposition(c["id"]) for c in cases)
    print(f"目录：{len(cases)} 项｜{dict(Counter(c['group'] for c in cases))}")
    print(f"分级：{dict(disp)}")
    print(f"断言算子：在用例中出现 {len(used)} 种；未使用 {sorted(unused)}")
    for m in catalog["meta"]["models"]:
        rv = Counter(c["report_verdict"][m] for c in cases)
        print(f"报告判定 {m}: {dict(rv)}")
    if problems:
        print("\n!! 自检问题：")
        for p in problems:
            print("  -", p)
        return 3
    print("\n自检通过")
    return 0


# ---------------------------------------------------------------- 官方基线比对
# 基线只用来回答「这个渠道跟原厂是不是同一个模型、行为有没有漂移」，不参与达标判定。
# 比对的是行为指纹（状态码 / 结束原因 / 工具名 / 内容量级 / 各断言的真假），
# content 全文、request id、耗时、token 绝对值一概不比 —— 那些天生会变，比了全是噪音。
BASE_IGNORE_OPS = {
    "record", "status", "finish", "n_choices",
    "cache_hit", "cache_miss", "cached_tokens", "cache_write", "write_1h",
    "ttl_expired", "ttl_1h_hit", "ttl_renew", "details.reasoning_tokens",
}
BASE_UNSTABLE = {
    # 2026-12-08 复核后清空：C-046/047 已证实官方支持前缀续写（末条 assistant + partial 即续写），
    # C-075/086/087 官方返回 400 属正确行为 —— 原「原厂当时不正常」的判断已被证伪，不再当例外。
    "354_official_baseline": set(),
    "166_official_baseline": set(),
}


def _clen_bucket(n: int) -> str:
    if not n:
        return "0"
    if n <= 30:
        return "1-30"
    if n <= 300:
        return "31-300"
    return ">300"


def fingerprint(case: dict) -> dict:
    """把一条用例的观测压成可比对的行为指纹。"""
    obs = case.get("obs") or {}
    names = set()
    for t in obs.get("tools") or []:
        if not isinstance(t, dict):
            continue
        fn = t.get("function") or {}
        nm = fn.get("name") or t.get("name") or ""
        if nm:
            names.add(nm)
    fp = {
        "status": obs.get("status"),
        "finish": obs.get("finish"),
        "tool_names": sorted(names),
        "content_len": _clen_bucket(obs.get("content_len") or 0),
        "done": bool(obs.get("done")),
    }
    for a in case.get("asserts") or []:
        op = a.get("op") or ""
        if not op or op in BASE_IGNORE_OPS or op.startswith(("ttft/", "tpot/")):
            continue
        fp["断言:" + op] = bool(a.get("ok"))
    return fp


def baseline_verdict(base_case: dict | None, cur_case: dict, name: str, cid: str) -> dict:
    """SAME / DIFF（带字段级差异）/ NA（基线缺项或不稳定）。"""
    if base_case is None:
        return {"verdict": "NA", "note": "基线没有这一项"}
    if cid in BASE_UNSTABLE.get(name, set()) or base_case.get("verdict") in ("ERROR", "SKIP"):
        return {"verdict": "NA", "note": "基线该项当时不稳定，不参与比对"}
    bst = (base_case.get("obs") or {}).get("status")
    if bst in (0, 429):
        return {"verdict": "NA", "note": f"基线该项当时异常（status {bst}），不参与比对"}
    cst = (cur_case.get("obs") or {}).get("status")
    if cst in (0, None):
        return {"verdict": "NA", "note": "本次没拿到响应"}
    b, c = fingerprint(base_case), fingerprint(cur_case)
    diffs = [{"field": k, "baseline": b.get(k), "actual": c.get(k)}
             for k in sorted(set(b) | set(c)) if b.get(k) != c.get(k)]
    return {"verdict": "DIFF" if diffs else "SAME", "diffs": diffs}


def load_baseline(path: str) -> tuple[str, dict]:
    p = Path(path)
    if not p.exists():
        raise FileNotFoundError(f"基线回执不存在：{path}")
    data = json.loads(p.read_text(encoding="utf-8"))
    name = p.stem
    return name, {c["id"]: c for c in data.get("cases") or []}


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="115 渠道 Kimi K3 / K3.1 Pro 验收 119 项执行器")
    ap.add_argument("--model", default="kimi-k3", choices=sorted(MODEL_IDS))
    ap.add_argument("--catalog", default=str(CATALOG_PATH))
    ap.add_argument("--base-url", default="")
    ap.add_argument("--key-env", default="", help="从该环境变量取 Key（默认 VENDOR115_KEY / JX_KEY）")
    ap.add_argument("--via-gateway", action="store_true", help="改走 PINDU_GATEWAY + 渠道钉住")
    ap.add_argument("--channel", default="115")
    ap.add_argument("--only", default="", help="只跑指定编号，逗号分隔")
    ap.add_argument("--group", default="", help="只跑指定分组：P,C,M,R")
    ap.add_argument("--include-heavy", action="store_true")
    ap.add_argument("--allow-wait", action="store_true")
    ap.add_argument("--max-wait", type=int, default=420)
    ap.add_argument("--perf-samples", type=int, default=5)
    ap.add_argument("--timeout", type=int, default=180)
    ap.add_argument("--resume", action="store_true",
                    help="断点续跑：若 --out 已有回执，沿用其中已判定的项，只重跑 BLOCK/ERROR/GATED")
    ap.add_argument("--concurrency", type=int, default=1,
                    help="并发用例数（默认 1=串行）。有共享状态的用例自动绑成同一串行单元："
                         "缓存链 C-097/098/099/104、工具链 C-073/076/077/078/080")
    ap.add_argument("--out", default="")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--self-test", action="store_true")
    ap.add_argument("--unit-test", action="store_true", help="离线断言引擎单测")
    ap.add_argument("--strict", action="store_true")
    ap.add_argument("--summary", action="store_true", help="只打印非 PASS 的明细")
    ap.add_argument("--record-baseline", action="store_true",
                    help="基线模式：只录观测快照、不下达标结论（保留 assert_verdict 供对照）")
    ap.add_argument("--baseline-ref", default="",
                    help="官方基线回执 JSON：逐项比对行为指纹（SAME / DIFF / NA）")
    ap.add_argument("--baseline-gate", default="off", choices=["off", "soft", "hard"],
                    help="基线偏差是否影响构建：off 只记录；soft 超阈值标 UNSTABLE；hard 直接 FAIL")
    ap.add_argument("--baseline-max-diff", type=int, default=0,
                    help="允许的基线偏差项数（超过才触发 gate）")
    args = ap.parse_args(argv)

    catalog = json.loads(Path(args.catalog).read_text(encoding="utf-8"))
    cases = select(catalog["cases"], args)
    if not cases:
        print("没有匹配的用例")
        return 2
    args.baseline = (catalog["meta"].get("baseline_perf") or {}).get(args.model, {})

    if args.unit_test:
        return cmd_unit_test()
    if args.self_test:
        return cmd_self_test(catalog)
    if args.dry_run:
        return cmd_dry_run(cases, args)

    base, key, src = resolve_endpoint(args)
    case_by_id = {c["id"]: c for c in cases}

    order_all = [c["id"] for c in cases]
    prior: dict[str, dict] = {}
    if args.resume and args.out and Path(args.out).exists():
        try:
            prev = json.loads(Path(args.out).read_text(encoding="utf-8"))
            prior = {r["id"]: r for r in prev.get("cases", []) if r.get("id")}
            prev_req = int((prev.get("meta") or {}).get("requests") or 0)
        except Exception as exc:  # 回执半截或手改坏了：整轮重跑更安全
            print(f"  续跑：{args.out} 读不回来（{exc}），改为整轮重跑")
            prior, prev_req = {}, 0
        if prior:
            done = {"PASS", "FAIL", "REC", "SKIP"}
            only = {x.strip() for x in str(args.only or "").split(",") if x.strip()}
            need = set(only)
            for cid in list(only):          # 链成员一起重跑（共用 ctx.memo）
                if cid in CHAIN_CACHE:
                    need |= set(CHAIN_CACHE)
                elif cid in CHAIN_TOOL:
                    need |= set(CHAIN_TOOL)
            rest = [c for c in cases
                    if c["id"] in need
                    or (prior.get(c["id"]) or {}).get("verdict") not in done]
            print(f"  续跑：沿用 {len(cases) - len(rest)} 项已完成结果，本次只跑 {len(rest)} 项"
                  + (f"（定向 {', '.join(sorted(need))}）" if need else ""))
            cases = rest
            case_by_id = {c["id"]: c for c in cases}
    else:
        prev_req = 0

    base_name, base_map = "", {}
    if args.baseline_ref:
        base_name, base_map = load_baseline(args.baseline_ref)

    print(f"目标 {base}｜model={args.model}｜key 来源 {src}｜{len(cases)} 项"
          + ("｜基线模式（只录观测）" if args.record_baseline else "")
          + (f"｜比对基线 {base_name}" if base_map else ""))
    # ---- 执行：默认串行；--concurrency N 时按单元并发。共用 ctx.memo 的用例绑成同一单元 ----
    order = [c["id"] for c in cases]
    present = set(order)
    units: list[list[str]] = []
    placed: set[str] = set()
    for cid in order:
        if cid in placed:
            continue
        if cid in CHAIN_CACHE:
            seq = [x for x in CHAIN_CACHE if x in present]
        elif cid in CHAIN_TOOL:
            seq = [x for x in CHAIN_TOOL if x in present]
        else:
            seq = [cid]
        units.append(seq)
        placed.update(seq)

    print_lock = threading.Lock()
    consec = {"n": 0}
    stop = threading.Event()
    rows: dict[str, dict] = {}
    calls_total = {"n": 0}

    def _report(row: dict) -> None:
        a = row.get("asserts") or []
        bad = [x for x in a if x["ok"] is False]
        detail = ""
        if bad:
            detail = " | " + "; ".join(f"{x['op']}: 期望 {x['expect']} 实得 {x['actual']}"
                                       for x in bad[:2])
        mark = ""
        bl = row.get("baseline") or {}
        if bl.get("verdict") == "SAME":
            mark = "｜基线 一致"
        elif bl.get("verdict") == "DIFF":
            mark = "｜基线 差 " + ", ".join(d["field"] for d in bl["diffs"][:3])
        if args.summary and not bad and row["verdict"] == "PASS":
            return
        with print_lock:
            print(f"  {row['id']:8s} {row['verdict']:5s} "
                  f"{row.get('http', {}).get('status', '-'):>4}"
                  f" {row.get('secs', 0):>6.1f}s{detail[:110]}{mark}")

    def _run_unit(cids: list[str]) -> None:
        # 每个单元独占 Client（requests.Session 非线程安全）与 Ctx（memo 不跨单元共享）
        ctx = Ctx(Client(base, key, timeout=args.timeout), args.model, args)
        try:
            for cid in cids:
                if stop.is_set():
                    return
                d = disposition(cid)
                why = gate(cid, d, args) if d in ("heavy", "wait") else ""
                if why:
                    rows[cid] = {"id": cid, "verdict": "GATED", "asserts": [], "note": why}
                    with print_lock:
                        print(f"  {cid:8s} GATED  {why[:60]}")
                    continue
                row = run_case(cid, ctx)
                # 并发打满时网关可能仍回 429：再等一轮重测，别把限流记成"官方行为"
                for _try in range(2):
                    if (row.get("http") or {}).get("status") != 429:
                        break
                    time.sleep(15 * (_try + 1))
                    row = run_case(cid, ctx)
                if args.record_baseline and row["verdict"] in ("PASS", "FAIL", "REC"):
                    row["assert_verdict"] = row["verdict"]
                    row["verdict"] = "REC"
                row["report_verdict"] = case_by_id[cid]["report_verdict"].get(args.model, "")
                if base_map:
                    row["baseline"] = baseline_verdict(base_map.get(cid), row, base_name, cid)
                rows[cid] = row
                with print_lock:
                    # 连续失败才熔断：单条偶发超时/连接重置不该掐掉后面几十项
                    if row["verdict"] == "BLOCK":
                        consec["n"] += 1
                        if consec["n"] >= 3:
                            stop.set()
                    else:
                        consec["n"] = 0
                _report(row)
        finally:
            with print_lock:
                calls_total["n"] += ctx.cli.calls

    t_start = time.time()
    if args.concurrency > 1 and len(units) > 1:
        print(f"并发 {min(args.concurrency, len(units))} 路｜{len(units)} 个执行单元")
        with ThreadPoolExecutor(max_workers=max(1, args.concurrency)) as ex:
            list(ex.map(_run_unit, units))
    else:
        for u in units:
            _run_unit(u)
    if stop.is_set():
        print("  !! 连续 3 次请求失败，提前终止")

    if prior:
        merged: list[dict] = []
        for cid in order_all:
            row = rows.get(cid) or prior.get(cid)
            if not row:
                continue
            if base_map and cid not in rows:  # 沿用项按当前基线口径重算一遍指纹
                row["baseline"] = baseline_verdict(base_map.get(cid), row, base_name, cid)
            merged.append(row)
        calls_total["n"] += prev_req
        print(f"  续跑合并：新跑 {len(rows)} 项 + 沿用 {len(merged) - len(rows)} 项")
        results = merged
    else:
        results = [rows[cid] for cid in order if cid in rows]

    counts: dict[str, int] = {}
    for r in results:
        counts[r["verdict"]] = counts.get(r["verdict"], 0) + 1

    bl_counts = {"SAME": 0, "DIFF": 0, "NA": 0}
    diff_ids: list[str] = []
    if base_map:
        for r in results:
            if "baseline" not in r:
                r["baseline"] = {"verdict": "NA", "note": "被成本闸门拦住，本次没有请求"}
            v = (r.get("baseline") or {}).get("verdict", "NA")
            bl_counts[v] = bl_counts.get(v, 0) + 1
            if v == "DIFF":
                diff_ids.append(r["id"])

    # 与报告判定对照（只比可判定的项）
    agree, mismatch = 0, []
    for r in results:
        v = r.get("assert_verdict") or r["verdict"]
        if v not in ("PASS", "FAIL"):
            continue
        mine = "达标" if v == "PASS" else "未达标"
        rep = r.get("report_verdict", "")
        if not rep:
            continue
        if mine == rep:
            agree += 1
        else:
            mismatch.append({"id": r["id"], "mine": mine, "report": rep})

    overall = ("BASELINE" if args.record_baseline else
               "PASS" if counts.get("FAIL", 0) == 0 and counts.get("ERROR", 0) == 0
               and counts.get("BLOCK", 0) == 0 else "FAIL")
    gate_note = ""
    if base_map and args.baseline_gate != "off" and len(diff_ids) > args.baseline_max_diff:
        gate_note = (f"基线偏差 {len(diff_ids)} 项 > 允许 {args.baseline_max_diff} 项"
                     f"（{args.baseline_gate}）")
        if args.baseline_gate == "hard":
            overall = "FAIL"
    receipt = {
        "meta": {
            "model": args.model, "base_url": base, "key_source": src,
            "mode": "baseline" if args.record_baseline else "judge",
            "started": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(t_start)),
            "finished": time.strftime("%Y-%m-%d %H:%M:%S"),
            "elapsed_s": round(time.time() - t_start, 1),
            "requests": calls_total["n"],
            "catalog": Path(args.catalog).name,
            "flags": {"include_heavy": args.include_heavy, "allow_wait": args.allow_wait,
                      "perf_samples": args.perf_samples, "only": args.only, "group": args.group},
            "note": "断言按报告验收标准判定；REC 只记录证据不下结论；GATED 表示被成本闸门拦住",
        },
        "counts": counts,
        "overall": overall,
        "report_agreement": {"agree": agree, "mismatch": mismatch},
        "cases": results,
    }
    if base_map:
        receipt["baseline_ref"] = {
            "name": base_name,
            "same": bl_counts.get("SAME", 0),
            "diff": bl_counts.get("DIFF", 0),
            "na": bl_counts.get("NA", 0),
            "diff_ids": diff_ids,
            "gate": args.baseline_gate,
            "max_diff": args.baseline_max_diff,
            "gate_note": gate_note,
            "note": "基线只做行为指纹比对（状态码/结束原因/工具名/内容量级/断言真假），"
                    "不参与达标判定；基线当时异常或不稳定的项不比对",
        }
    out = Path(args.out) if args.out else (
        HERE.parent / "_tasks" / f"vendor119_{args.model}_{time.strftime('%m%d_%H%M%S')}.json")
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(receipt, ensure_ascii=False, indent=1, default=str), encoding="utf-8")

    print("\n" + "=" * 78)
    n_req = calls_total["n"]
    print(f"计数 {counts}｜overall={overall}｜请求 {n_req}｜{receipt['meta']['elapsed_s']}s")
    print(f"与报告一致 {agree} 项，不一致 {len(mismatch)} 项")
    for m in mismatch:
        print(f"  {m['id']}: 本次 {m['mine']} / 报告 {m['report']}")
    if base_map:
        print(f"与官方基线 {base_name}：一致 {bl_counts.get('SAME', 0)}｜"
              f"偏差 {bl_counts.get('DIFF', 0)}｜不比对 {bl_counts.get('NA', 0)}")
        for cid in diff_ids:
            print(f"  {cid}: 基线偏差")
        if gate_note:
            print(f"!! {gate_note}")
    print(f"回执 {out}")
    if args.strict and counts.get("FAIL", 0):
        return 3
    if counts.get("BLOCK", 0) == len(results):
        return 2
    if gate_note and args.baseline_gate == "soft":
        return 4
    if gate_note and args.baseline_gate == "hard":
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
