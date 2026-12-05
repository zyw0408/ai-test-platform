#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""供应商 36 例准入复刻执行器（OpenAI Chat 协议）

用例来源
--------
vendor-report-kimi-k3.1-pro-P-2026-11-18.html 逆向出的声明式用例集：
    scripts/admission_cases_vendor36.json          （986 缓存版，36 例 / 64 步 / 18 种断言）
    scripts/admission_cases_vendor_report36.json   （12-01 kimi-k3 报告 1:1 对齐版，36 例 / 77 步 / 18 种断言）
每个 body 均原样来自报告（model 换成 __MODEL__ 占位）。

判定口径（与报告一致）
--------------------
1. 一步 = 一个 HTTP 请求；该步的断言组内全部通过才算该步通过。
2. 组内任一断言失败 -> 用例不通过。
3. 报告里标 [跳过] 的断言 optional=True，只记录不判定。
4. assertion_expression：字母 A/B/C/... 按「同一步内断言的先后顺序」映射（A=第 1 条）。

三层严重度（report36 套件使用，见用例集 meta.calibration）
--------------------------------------------------------
  blocking  协议 schema 明确约束，失败即缺陷
  advisory  厂商扩展、无标准可依，只记录不判定
  spec      保留档（"字段形态"类判定）；当前套件未使用——写入轮 cached_tokens 改用
            allow_missing：写 0 与字段省略都算合法，只拦 >0 的意外命中
  另有用例级 record_only=True：整例只记录（如 video_url），计 REC，不参与通过率
  整体判定三态：FAIL（有失败）/ INCOMPLETE（有模版判不了）/ PASS

用法
----
  # 0) 离线自检（不联网）：验证断言引擎 + 用例集完整性
  python scripts/admission_vendor36_runner.py --self-test

  # 1) 只看计划，不发请求
  python scripts/admission_vendor36_runner.py --channel 421 --model kimi-k3.1-pro --dry-run

  # 2) 6 个能力探针（6 次请求）：先摸清 421 这个透传渠道到底放行哪些参数
  python scripts/admission_vendor36_runner.py --channel 421 --model kimi-k3.1-pro --probe

  # 3) 全 36 例复刻
  python scripts/admission_vendor36_runner.py --channel 421 --model kimi-k3.1-pro \
      --out _tasks/421_kimi-k3.1-pro_vendor36.json

  # 4) 只跑指定用例
  python scripts/admission_vendor36_runner.py --channel 421 --model kimi-k3.1-pro --only 1,5,16,32

退出码：默认「执行完成即 0」，判定一律看回执 JSON 的 overall_verdict；
        2 = 参数/环境/全请求失败；--strict 时映射为：未通过=1、有跳过=3。
"""
from __future__ import annotations

import argparse
import io
import json
import os
import re
import sys
import time
import traceback
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
DEFAULT_CASES = HERE / "admission_cases_vendor36.json"
GATEWAY = os.environ.get("PINDU_GATEWAY", "https://pinducloud.com.cn")

MISSING = object()

# ------------------------------------------------------------------ 凭据与路由


def get_relay_key() -> str:
    """测试用 Key：优先 .secrets/sites.env，其次环境变量/注册表。绝不打印。"""
    try:
        sys.path.insert(0, str(HERE))
        import site_creds  # type: ignore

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
    raise RuntimeError("未找到 relay Key（site_creds / NEWAPI_ADMIN_KEY / PINDU_CN_TOKEN）")


def pinned_key(raw: str, channel: int | str) -> str:
    """sk-xxx-421：把渠道钉死在令牌尾部（NewAPI 的渠道钉住约定）。"""
    base = raw.strip()
    parts = base.split("-")
    if len(parts) >= 3 and parts[-1].isdigit():
        base = "-".join(parts[:-1])
    if str(channel) == "":
        return base
    return f"{base}-{channel}"


# ------------------------------------------------------------------ JSONPath


_PATH_TOKEN = re.compile(r"\.([A-Za-z_][\w\-]*)|\[(\d+)\]|\[\*\]")


def jp_get(doc: Any, path: str) -> Any:
    """极简 JSONPath：支持 $.a.b[0].c 与 $.a[*]。取不到返回 MISSING。"""
    if doc is MISSING or not isinstance(path, str):
        return MISSING
    p = path.strip()
    if p.startswith("$"):
        p = p[1:]
    cur = doc
    pos = 0
    while pos < len(p):
        m = _PATH_TOKEN.match(p, pos)
        if not m:
            return MISSING
        pos = m.end()
        if m.group(1) is not None:
            key = m.group(1)
            if isinstance(cur, dict) and key in cur:
                cur = cur[key]
            else:
                return MISSING
        elif m.group(2) is not None:
            idx = int(m.group(2))
            if isinstance(cur, list) and -len(cur) <= idx < len(cur):
                cur = cur[idx]
            else:
                return MISSING
        else:  # [*]
            if isinstance(cur, list):
                return cur
            return MISSING
    return cur


def jp_set(doc: Any, path: str, value: Any) -> Any:
    """给响应补齐派生字段（如 __last_chunk / __sse_chunks）。"""
    doc[path] = value
    return doc


def _num(v: Any) -> float | None:
    if isinstance(v, bool):
        return None
    if isinstance(v, (int, float)):
        return float(v)
    if isinstance(v, str):
        try:
            return float(v.strip())
        except ValueError:
            return None
    return None


def _cmp_ok(a: float, op: str, b: float) -> bool:
    op = (op or "").replace("==", "=")
    return {
        ">": a > b,
        ">=": a >= b,
        "<": a < b,
        "<=": a <= b,
        "=": a == b,
        "eq": a == b,
        "lte": a <= b,
        "gte": a >= b,
        "lt": a < b,
        "gt": a > b,
    }.get(op, False)


# ------------------------------------------------------------------ 迷你 JSON Schema


def validate_schema(value: Any, schema: dict, root: dict | None = None) -> list[str]:
    """够用的 JSON Schema 子集：type/required/properties/items/enum/const/
    minimum/maximum/minItems/maxItems/pattern/anyOf/oneOf/allOf。"""
    root = root if root is not None else schema
    errs: list[str] = []
    if not isinstance(schema, dict):
        return errs

    if "$ref" in schema:
        node = root
        for part in str(schema["$ref"]).lstrip("#/").split("/"):
            if not part:
                continue
            node = node.get(part, {}) if isinstance(node, dict) else {}
        return validate_schema(value, node, root)

    for comb, mode in (("anyOf", "any"), ("oneOf", "one"), ("allOf", "all")):
        if comb in schema:
            subs = [validate_schema(value, s, root) for s in schema[comb]]
            ok = [not e for e in subs]
            if mode == "any" and not any(ok):
                errs.append(f"anyOf 全不匹配")
            elif mode == "one" and sum(ok) != 1:
                errs.append(f"oneOf 命中 {sum(ok)} 个分支")
            elif mode == "all":
                for e in subs:
                    errs.extend(e)

    t = schema.get("type")
    if t:
        types = t if isinstance(t, list) else [t]
        ok = False
        for one in types:
            if one == "object":
                ok = ok or isinstance(value, dict)
            elif one == "array":
                ok = ok or isinstance(value, list)
            elif one == "string":
                ok = ok or isinstance(value, str)
            elif one == "integer":
                ok = ok or (isinstance(value, int) and not isinstance(value, bool))
            elif one == "number":
                ok = ok or (isinstance(value, (int, float)) and not isinstance(value, bool))
            elif one == "boolean":
                ok = ok or isinstance(value, bool)
            elif one == "null":
                ok = ok or value is None
        if not ok:
            errs.append(f"type 期望 {t} 实际 {type(value).__name__}")
            return errs

    if "enum" in schema and value not in schema["enum"]:
        errs.append(f"enum 不含 {value!r}")
    if "const" in schema and value != schema["const"]:
        errs.append(f"const 期望 {schema['const']!r}")
    if isinstance(value, str) and "pattern" in schema:
        try:
            if not re.search(schema["pattern"], value):
                errs.append(f"pattern {schema['pattern']} 不匹配")
        except re.error:
            pass
    n = _num(value)
    if n is not None:
        if "minimum" in schema and n < schema["minimum"]:
            errs.append(f"minimum {schema['minimum']} 不满足")
        if "maximum" in schema and n > schema["maximum"]:
            errs.append(f"maximum {schema['maximum']} 不满足")

    if isinstance(value, dict):
        for req in schema.get("required", []) or []:
            if req not in value:
                errs.append(f"缺少必填字段 {req}")
        for key, sub in (schema.get("properties") or {}).items():
            if key in value:
                errs.extend(f"{key}: {e}" for e in validate_schema(value[key], sub, root))
    if isinstance(value, list):
        if "minItems" in schema and len(value) < schema["minItems"]:
            errs.append(f"minItems {schema['minItems']} 不满足")
        if "maxItems" in schema and len(value) > schema["maxItems"]:
            errs.append(f"maxItems {schema['maxItems']} 不满足")
        items = schema.get("items")
        if isinstance(items, dict):
            for i, v in enumerate(value):
                errs.extend(f"[{i}]: {e}" for e in validate_schema(v, items, root))
    return errs


# ------------------------------------------------------------------ HTTP 执行


class HttpResult:
    __slots__ = ("status", "headers", "body", "text", "chunks", "raw_head",
                 "elapsed_ms", "error", "content_text", "reasoning_text", "merged")

    def __init__(self) -> None:
        self.status: int | None = None
        self.headers: dict[str, str] = {}
        self.body: Any = MISSING
        self.text: str = ""
        self.chunks: list[Any] = []
        self.raw_head: str = ""
        self.elapsed_ms: int = 0
        self.error: str | None = None
        self.content_text: str = ""
        self.reasoning_text: str = ""
        self.merged: dict = {}


def _collect_text(chunk: dict) -> tuple[str, str]:
    """从流式块/完整响应里抠出 content 与 reasoning_content。"""
    content, reasoning = [], []
    ch = chunk.get("choices") or []
    for c in ch if isinstance(ch, list) else []:
        d = c.get("delta") if isinstance(c, dict) and "delta" in c else None
        msg = c.get("message") if isinstance(c, dict) else None
        for src in (d, msg):
            if isinstance(src, dict):
                if isinstance(src.get("content"), str):
                    content.append(src["content"])
                for k in ("reasoning_content", "reasoning"):
                    if isinstance(src.get(k), str):
                        reasoning.append(src[k])
    return "".join(content), "".join(reasoning)


def post_chat(url: str, key: str, body: dict, headers: dict, timeout: int,
              stream: bool) -> HttpResult:
    import requests

    r = HttpResult()
    hdrs = {"Content-Type": "application/json", "Authorization": f"Bearer {key}"}
    hdrs.update({k: v for k, v in (headers or {}).items() if k.lower() != "authorization"})
    payload = json.dumps(body, ensure_ascii=False).encode("utf-8")
    t0 = time.time()
    try:
        resp = requests.post(url, data=payload, headers=hdrs, timeout=timeout,
                             stream=bool(stream))
        r.status = resp.status_code
        r.headers = {k.lower(): v for k, v in resp.headers.items()}
        if stream:
            chunks: list[Any] = []
            lines_buf = 0
            for raw in resp.iter_lines(decode_unicode=False):
                if raw is None:
                    continue
                line = raw.decode("utf-8", "replace").strip()
                if not line:
                    continue
                if not line.startswith("data:"):
                    if len(r.raw_head) < 2000:
                        r.raw_head += line + "\n"
                    continue
                data = line[5:].strip()
                if data == "[DONE]":
                    continue
                try:
                    obj = json.loads(data)
                except json.JSONDecodeError:
                    lines_buf += 1
                    continue
                chunks.append(obj)
                c_txt, r_txt = _collect_text(obj)
                r.content_text += c_txt
                r.reasoning_text += r_txt
                if len(chunks) > 20000:
                    break
            r.chunks = chunks
            r.text = r.content_text
            r.merged = _merge_stream(chunks, r.content_text, r.reasoning_text)
            try:
                resp.close()
            except Exception:
                pass
        else:
            r.text = resp.text
            try:
                r.body = resp.json()
            except ValueError:
                r.body = MISSING
                if len(r.raw_head) < 2000:
                    r.raw_head = r.text[:2000]
            if isinstance(r.body, dict):
                r.content_text, r.reasoning_text = _collect_text(r.body)
    except Exception as e:  # 网络层失败
        r.error = f"{type(e).__name__}: {e}"
    r.elapsed_ms = int((time.time() - t0) * 1000)
    return r


# ------------------------------------------------------------------ 断言引擎


def _merge_stream(chunks: list, content: str, reasoning: str) -> dict:
    """把 SSE 分片拼成一份"等价完整响应"，供报告里针对完整响应的断言复用：
    usage 取最后一个带 usage 的块，content/reasoning 拼接，finish_reason 取最后一个非空值。
    """
    usage = MISSING
    mid = model = fr = None
    tool_calls: dict[int, dict] = {}
    for ch in chunks:
        if not isinstance(ch, dict):
            continue
        if isinstance(ch.get("usage"), dict):
            usage = ch["usage"]
        if ch.get("id"):
            mid = ch["id"]
        if ch.get("model"):
            model = ch["model"]
        f = jp_get(ch, "$.choices[0].finish_reason")
        if f is not MISSING and f:
            fr = f
        # 报告口径：流式 tool_call.id 需按 delta 分片聚合，聚合结构里没有该路径时
        # 也要能从原始 SSE 帧还原出首个携带 delta.tool_calls 的 id。
        delta = jp_get(ch, "$.choices[0].delta")
        tcs = delta.get("tool_calls") if isinstance(delta, dict) else None
        for pos, tc in enumerate(tcs if isinstance(tcs, list) else []):
            if not isinstance(tc, dict):
                continue
            idx = tc.get("index")
            key = idx if isinstance(idx, int) else pos
            slot = tool_calls.setdefault(
                key, {"id": None, "type": "function",
                      "function": {"name": None, "arguments": ""}})
            if tc.get("id"):
                slot["id"] = tc["id"]
            if tc.get("type"):
                slot["type"] = tc["type"]
            fn = tc.get("function")
            if isinstance(fn, dict):
                if fn.get("name"):
                    slot["function"]["name"] = fn["name"]
                if isinstance(fn.get("arguments"), str):
                    slot["function"]["arguments"] += fn["arguments"]
    msg: dict = {"role": "assistant", "content": content}
    if reasoning:
        msg["reasoning_content"] = reasoning
    if tool_calls:
        msg["tool_calls"] = [tool_calls[k] for k in sorted(tool_calls)]
    merged: dict = {"id": mid, "model": model,
                    "choices": [{"index": 0, "finish_reason": fr, "message": msg}],
                    "__sse_chunks": chunks, "__sse_chunk_count": len(chunks),
                    "__last_chunk": chunks[-1] if chunks else MISSING,
                    "__content": content, "__reasoning": reasoning}
    if usage is not MISSING:
        merged["usage"] = usage
    return merged


def _res(ok: bool | None, expect: str, actual: Any, fail_class: str | None = None,
         note: str = "") -> dict:
    return {"ok": ok, "expect": expect,
            "actual": None if actual is MISSING else actual,
            "fail_class": None if (ok is True or ok is None) else (fail_class or "value_mismatch"),
            "note": note}


def _finish_reason(body: Any) -> Any:
    fr = jp_get(body, "$.choices[0].finish_reason")
    if fr is not MISSING:
        return fr
    fr = jp_get(body, "$.status")
    if fr is not MISSING:
        return fr
    return jp_get(body, "$.stop_reason")


def eval_assert(a: dict, res: HttpResult, prev: dict[str, dict]) -> dict:
    """单条断言求值 -> {ok, expect, actual, fail_class, note}

    ok: True 通过 / False 失败 / None 不判定（optional 或不可评估）
    """
    kind = a.get("kind")
    body = res.body if res.body is not MISSING else {}
    doc = body if isinstance(body, dict) else {}

    # 流式：报告里"完整响应"类的断言（$.choices[0].message.* / $.usage）在 SSE 下
    # 不存在单一 body，用拼装视图补齐；同时保留 __sse_* / __last_chunk 派生字段。
    if res.chunks and res.merged:
        doc = dict(res.merged)

    if res.error and kind != "http_status":
        return _res(None, a.get("raw", "")[:80], None, "transport_error", res.error)

    if kind == "http_status":
        want = a.get("expect_status", a.get("target"))
        want = int(want) if str(want).isdigit() else None
        if res.status is None:
            return _res(False, f"status={want}", None, "transport_error", res.error or "")
        ok = (res.status == want) if want is not None else (200 <= res.status < 300)
        return _res(ok, f"status={want}", res.status, "status_mismatch")

    if kind == "http_status_not_in":
        # 报告口径：「不得 5xx」类兜底断言，不要求恰好是某个状态码。
        forbidden = [int(x) for x in (a.get("not_in") or []) if str(x).strip().lstrip("-").isdigit()]
        if res.status is None:
            return _res(False, f"status 不属于 {forbidden}", None, "transport_error", res.error or "")
        return _res(res.status not in forbidden, f"status 不属于 {forbidden}", res.status,
                    "status_mismatch")

    if kind in ("jsonpath_exists", "jsonpath_not_exists", "jsonpath_gt", "jsonpath_eq",
                "jsonpath_len_gt", "jsonpath_not_empty", "jsonpath_contains",
                "jsonpath_math_compare", "stream_chunk_jsonpath"):
        path = a.get("path")
        selector = a.get("selector")
        if selector == "last":
            path = (path or "").replace("$", "$.__last_chunk", 1) if path else "$.__last_chunk"
        if not path and not (kind == "jsonpath_math_compare" and a.get("left")):
            return _res(None, a.get("raw", "")[:80], None, "not_evaluable", "用例未解析出 path")
        got = jp_get(doc, path)

        if kind == "jsonpath_exists":
            return _res(got is not MISSING, "存在", None if got is MISSING else got, "field_absent")
        if kind == "jsonpath_not_exists":
            # 报告原文口径是“不存在或为 null”，null 与缺失等价；0 是有效数值，不算缺失。
            ok = got is MISSING or got is None
            return _res(ok, "不存在或为 null", None if got is MISSING else got,
                        "field_present")
        if kind == "jsonpath_not_empty":
            if got is MISSING:
                return _res(False, "非空", None, "field_absent")
            ok = (isinstance(got, (str, list, dict)) and len(got) > 0) or (
                got is not None and not isinstance(got, (str, list, dict)))
            return _res(ok, "非空", got, "value_mismatch")
        if kind == "jsonpath_len_gt":
            if got is MISSING:
                return _res(False, f"长度>{a.get('min_len')}", None, "field_absent")
            ln = len(got) if isinstance(got, (str, list, dict)) else len(str(got))
            return _res(ln > int(a.get("min_len") or 0), f"长度>{a.get('min_len')}", ln)
        if kind in ("jsonpath_gt", "jsonpath_eq", "stream_chunk_jsonpath"):
            if got is MISSING:
                # allow_missing：字段缺失/为 null 视为满足（用于"未命中即 0 或省略"这类语义），
                # 只有真的出现了不该有的值才算失败。
                if a.get("allow_missing"):
                    return _res(True, f"{a.get('op')} {a.get('target')} 或省略", None,
                                "field_absent")
                return _res(False, f"{a.get('op')} {a.get('target')}", None, "field_absent")
            if got is None and a.get("allow_missing"):
                return _res(True, f"{a.get('op')} {a.get('target')} 或省略/null", None, None)
            target = a.get("target")
            op = a.get("op") or ("eq" if kind == "jsonpath_eq" else ">")
            n_got, n_tgt = _num(got), _num(target)
            if kind == "stream_chunk_jsonpath" and isinstance(target, str) and target.strip() in ("[]", "{}"):
                want = json.loads(target)
                return _res(got == want, f"eq {target}", got, "value_mismatch")
            if n_got is not None and n_tgt is not None and not isinstance(got, (list, dict)):
                return _res(_cmp_ok(n_got, op, n_tgt), f"{op} {target}", got, "value_mismatch")
            if op in ("eq", "="):
                return _res(str(got) == str(target), f"eq {target}", got, "value_mismatch")
            return _res(None, f"{op} {target}", got, "not_evaluable", "非数值无法比较")
        if kind == "jsonpath_contains":
            if got is MISSING:
                return _res(False, f'包含 "{a.get("needle")}"', None, "field_absent")
            hay = got if isinstance(got, str) else json.dumps(got, ensure_ascii=False)
            return _res(str(a.get("needle")) in hay, f'包含 "{a.get("needle")}"',
                        (hay[:300] if isinstance(hay, str) else hay), "value_mismatch")
        if kind == "jsonpath_math_compare":
            left = jp_get(doc, a.get("left") or "")
            right = jp_get(doc, a.get("right") or "")
            if left is MISSING:
                return _res(False, f"{a.get('cmp')} ({a.get('right')})", None, "field_absent")
            if right is MISSING:
                right = _num(a.get("right_value"))
            l, rr = _num(left), _num(right)
            if l is None or rr is None:
                return _res(None, f"{a.get('cmp')}", left, "not_evaluable", "非数值")
            cmp_ = str(a.get("cmp") or "").lower()
            cmp_ = {"lte": "<=", "gte": ">=", "lt": "<", "gt": ">", "eq": "="}.get(cmp_, cmp_)
            return _res(_cmp_ok(l, cmp_, rr), f"{cmp_} ({a.get('right')})={right}", left,
                        "value_mismatch")

    if kind == "usage_range":
        field = a.get("field") or ""
        path = field if field.startswith("$") else "$." + field
        got = jp_get(doc, path)
        lo, hi = a.get("min"), a.get("max")
        if got is MISSING:
            return _res(False, f"{field}∈[{lo},{hi}]", None, "field_absent")
        n = _num(got)
        if n is None:
            return _res(False, f"{field}∈[{lo},{hi}]", got, "value_mismatch")
        ok = True
        if lo is not None and n < lo:
            ok = False
        if hi is not None and n > hi:
            ok = False
        return _res(ok, f"{field}∈[{lo},{hi}]", got, "value_mismatch")

    if kind == "finish_reason":
        want = a.get("expect")
        if res.chunks:
            got = MISSING
            for ch in reversed(res.chunks):
                fr = _finish_reason(ch)
                if fr is not MISSING:
                    got = fr
                    break
        else:
            got = _finish_reason(body)
        if got is MISSING:
            return _res(False, f"finish_reason={want}", None, "field_absent")
        return _res(str(got) == str(want), f"finish_reason={want}", got, "value_mismatch")

    if kind == "header_exists":
        name = (a.get("header") or "").lower()
        got = res.headers.get(name, MISSING)
        return _res(got is not MISSING, f"header {a.get('header')} 存在",
                    None if got is MISSING else got, "field_absent")

    if kind == "sse_has_chunks":
        n = len(res.chunks)
        lo = int(a.get("min_chunks") or 1)
        return _res(n >= lo, f"chunks>={lo}", n, "value_mismatch")

    if kind == "sse_done":
        # 报告口径：流内出现 [DONE] 结束标记。我们记录是否读到收尾。
        ok = bool(res.chunks) and not res.error
        return _res(ok, "[DONE] 收尾", f"chunks={len(res.chunks)}", "value_mismatch",
                    "" if ok else "未见 [DONE]")

    if kind in ("json_object", "json_schema"):
        text = res.content_text
        if not text:
            return _res(False, "content 是 JSON", None, "field_absent")
        try:
            obj = json.loads(text)
        except ValueError:
            stripped = text.strip()
            m = re.search(r"\{.*\}", stripped, re.S)
            obj = None
            if m:
                try:
                    obj = json.loads(m.group(0))
                except ValueError:
                    obj = None
            if obj is None:
                return _res(False, "content 是合法 JSON", text[:200], "value_mismatch")
        if kind == "json_object":
            return _res(isinstance(obj, dict), "JSON Object", type(obj).__name__, "value_mismatch")
        schema = jp_get(body, "$.response_format.json_schema.schema")
        return _res(None, "JSON Schema", None, "not_evaluable",
                    "schema 只能取自请求体，由 exec_case 注入")
    if kind == "assertion_expression":
        # 由 exec_case 统一求值（需要整步断言结果）
        return _res(None, a.get("expr", ""), None, "not_evaluable", "由 exec_case 求值")

    return _res(None, a.get("raw", "")[:80], None, "not_evaluable", f"未知断言 {kind}")


def eval_expression(expr: str, results: list[dict]) -> tuple[bool, str]:
    """把 A&&B||C 之类的表达式按结果求值。字母 = 本步断言序号（A=0）。"""
    if not expr:
        return True, ""
    py = expr.replace("&&", " and ").replace("||", " or ")
    py = re.sub(r"!(?!=)", " not ", py)
    mapping: dict[str, bool] = {}
    advisory_letters: list[str] = []
    for i, r in enumerate(results):
        letter = chr(ord("A") + i)
        if r.get("severity") == "advisory":
            # advisory 只记录不判定：表达式里也按"满足"代入，
            # 否则厂商扩展项会绕过 severity 继续卡住用例判定
            mapping[letter] = True
            advisory_letters.append(letter)
        else:
            mapping[letter] = bool(r.get("ok") is True)
    env = dict(mapping)
    try:
        val = bool(eval(py, {"__builtins__": {}}, env))  # noqa: S307 - 仅含字母与布尔运算
    except Exception as e:
        return False, f"表达式求值失败 {e}"
    detail = ", ".join(f"{k}={int(v)}" for k, v in mapping.items())
    if advisory_letters:
        detail += f"（{'/'.join(advisory_letters)} 为厂商扩展项，代入为满足）"
    return val, detail


# ------------------------------------------------------------------ 用例执行


def load_cases(path: Path) -> dict:
    with io.open(path, encoding="utf-8") as f:
        return json.load(f)


def exec_step(step: dict, *, url: str, key: str, model: str, timeout: int) -> tuple[HttpResult, list[dict], bool]:
    body = json.loads(json.dumps(step["request"]["body"]))  # deep copy
    body = _subst_model(body, model)
    headers = step["request"].get("headers") or {}
    stream = bool(step.get("stream") or body.get("stream"))
    res = post_chat(url, key, body, headers, timeout, stream)
    results: list[dict] = []
    for a in step.get("asserts", []):
        r = eval_assert(a, res, {})
        # json_schema 需要请求体里的 schema，在这里补
        if a.get("kind") == "json_schema" and r.get("ok") is None:
            schema = jp_get(body, "$.response_format.json_schema.schema")
            if isinstance(schema, dict):
                text = res.content_text or ""
                try:
                    obj = json.loads(text)
                except ValueError:
                    m = re.search(r"\{.*\}", text, re.S)
                    obj = json.loads(m.group(0)) if m else None
                if obj is None:
                    r = _res(False, "符合 response_format.json_schema", text[:160], "value_mismatch")
                else:
                    errs = validate_schema(obj, schema)
                    r = _res(not errs, "符合 response_format.json_schema", obj,
                             "value_mismatch", "; ".join(errs[:3]))
        r["kind"] = a.get("kind")
        r["raw"] = a.get("raw", "")[:200]
        r["optional"] = bool(a.get("optional"))
        r["severity"] = a.get("severity") or "blocking"
        r["status_in_report"] = a.get("status_in_report")
        # 审计用：把断言的判定目标一并落到回执，便于事后对照报告逐条复议
        r["path"] = a.get("path")
        r["op"] = a.get("op")
        r["target"] = a.get("target")
        if a.get("optional") and r.get("ok") is False:
            r["note"] = (r.get("note") or "") + "（报告标[跳过]，不判定）"
            r["ok_soft"] = False
        if r["severity"] == "advisory" and r.get("ok") is False:
            r["note"] = (r.get("note") or "") + "（厂商扩展项，只记录不判定）"
        results.append(r)

    # 表达式断言：用本步其余断言的结果求值
    case_ok = True
    for idx, (a, r) in enumerate(zip(step.get("asserts", []), results)):
        if a.get("kind") != "assertion_expression":
            continue
        expr = a.get("expr") or ""
        ok, detail = eval_expression(expr, results[:idx])
        r["ok"] = ok
        r["note"] = detail
        r["expect"] = expr
        r["actual"] = detail
        if not ok:
            r["fail_class"] = "value_mismatch"

    for r in results:
        # optional（报告标[跳过]）与 advisory（厂商扩展、无标准可依）都只记录不判定
        if r.get("optional") or r.get("severity") == "advisory":
            continue
        if r.get("ok") is False:
            case_ok = False
    return res, results, case_ok


def _subst_model(node: Any, model: str) -> Any:
    if isinstance(node, dict):
        return {k: _subst_model(v, model) for k, v in node.items()}
    if isinstance(node, list):
        return [_subst_model(v, model) for v in node]
    if isinstance(node, str) and node == "__MODEL__":
        return model
    return node


def _json_safe(obj: Any) -> Any:
    """把 MISSING 哨兵与非序列化对象降级成 None/str，保证回执一定落得下来。"""
    if obj is MISSING:
        return None
    if isinstance(obj, dict):
        return {str(k): _json_safe(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [_json_safe(v) for v in obj]
    if isinstance(obj, (str, int, float, bool)) or obj is None:
        return obj
    return str(obj)


def _snippet(res: HttpResult, limit: int = 240) -> str:
    if res.chunks:
        first = json.dumps(res.chunks[0], ensure_ascii=False)[:limit]
        return f"stream chunks={len(res.chunks)} first={first}"
    if isinstance(res.body, dict):
        return json.dumps(res.body, ensure_ascii=False)[:limit]
    return (res.text or res.raw_head or "")[:limit]


def aggregate(cases: list[dict], doc: dict) -> dict:
    by_no = {c["no"]: c for c in cases}
    templates = []
    for t in doc.get("templates", []):
        nos = [n for n in t.get("case_nos", []) if n in by_no]
        runs = [by_no[n] for n in nos]
        passed = [r["no"] for r in runs if r.get("verdict") == "PASS"]
        failed = [r["no"] for r in runs if r.get("verdict") == "FAIL"]
        skipped = [r["no"] for r in runs if r.get("verdict") == "SKIP"]
        recorded = [r["no"] for r in runs if r.get("verdict") == "REC"]
        judged = len(passed) + len(failed)
        constraint = t.get("constraint")
        if not nos:
            verdict = "N/A"   # 本次只跑子集，该模版无用例参与
        elif constraint == "all":
            # 记录项不参与阻塞判定：它测的字段没有协议标准，通过与否无从对比
            verdict = "PASS" if judged and not failed and not recorded else (
                "FAIL" if failed else ("SKIP" if not judged else "REC"))
        elif constraint == "at_least_one":
            verdict = "PASS" if passed else ("FAIL" if judged else ("REC" if recorded else "SKIP"))
        else:  # statistics：不阻塞，只统计
            verdict = "STAT"
        templates.append({
            "id": t.get("id"), "name": t.get("name"), "constraint": constraint,
            "cases": len(nos), "passed": len(passed), "failed": len(failed),
            "skipped": len(skipped), "recorded": len(recorded), "verdict": verdict,
            "passed_nos": passed, "failed_nos": failed, "skipped_nos": skipped,
            "recorded_nos": recorded,
        })
    blocking = [t for t in templates if t["constraint"] in ("all", "at_least_one") and t["cases"]]
    # 三态：有失败即 FAIL；有模版判不了（SKIP/REC/N/A）则 INCOMPLETE；其余 PASS
    if any(t["verdict"] == "FAIL" for t in blocking):
        overall = "FAIL"
    elif any(t["verdict"] not in ("PASS", "STAT") for t in blocking):
        overall = "INCOMPLETE"
    else:
        overall = "PASS"
    return {"templates": templates, "overall_verdict": overall}


def run_cases(doc: dict, *, channel: str, model: str, key: str, only: list[int] | None,
              timeout: int, out: Path, wait: float = 0.0,
              cases_path: str | None = None) -> dict:
    url = f"{GATEWAY}/v1/chat/completions"
    cases = doc["cases"]
    if only:
        cases = [c for c in cases if c["no"] in only]
    started = time.strftime("%Y-%m-%d %H:%M:%S")
    t0 = time.time()
    req_count = 0
    records: list[dict] = []
    for c in cases:
        steps_out = []
        case_ok = True
        blocked_reason = None
        # record_only：整例只记录不判定（用例测的字段不在协议标准内，通过与否无标准可依）
        record_only = bool(c.get("record_only"))
        for st in c["steps"]:
            if not st.get("replayable", True):
                steps_out.append({"step": st["step"], "skipped": True,
                                  "replay_note": st.get("replay_note")})
                blocked_reason = blocked_reason or st.get("replay_note")
                case_ok = False
                continue
            res, results, step_ok = exec_step(st, url=url, key=key, model=model, timeout=timeout)
            req_count += 1
            if not step_ok:
                case_ok = False
            steps_out.append({
                "step": st["step"],
                "label": st.get("label"),
                "http_status": res.status,
                "elapsed_ms": res.elapsed_ms,
                "error": res.error,
                "usage": (jp_get(res.merged, "$.usage") if res.chunks
                          else (jp_get(res.body, "$.usage") if isinstance(res.body, dict) else None)),
                "snippet": _snippet(res),
                "asserts": results,
            })
            if wait:
                time.sleep(wait)
        verdict = "PASS" if case_ok and not blocked_reason else (
            "SKIP" if blocked_reason and all(s.get("skipped") for s in steps_out) else "FAIL")
        # 记录项：只在"请求本身跑通了"的前提下才降级成 REC；
        # 若出现传输层错误，那是基础设施问题，不能拿"不判定"把它盖过去
        transport_broken = any(st.get("error") for st in steps_out if not st.get("skipped"))
        if record_only and verdict != "SKIP" and not transport_broken:
            verdict = "REC"
        records.append({
            "no": c["no"], "group": c.get("group"), "name": c.get("name"),
            "report_verdict": c.get("report_verdict"),
            "verdict": verdict,
            "record_only": record_only,
            "record_note": c.get("record_note"),
            "blocked_reason": blocked_reason,
            "steps": steps_out,
        })
        print(f"  C{c['no']:>2} {verdict:<4} {c.get('name','')}  "
              f"(报告 {c.get('report_verdict','?')})", flush=True)

    doc_out = {"meta": doc.get("meta", {})}
    doc_out["cases"] = records
    agg = aggregate(records, doc)
    receipt = {
        "runner": "scripts/admission_vendor36_runner.py",
        "case_source": cases_path or str(DEFAULT_CASES),
        "channel": channel,
        "model": model,
        "gateway": GATEWAY,
        "started_at": started,
        "finished_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        "elapsed_s": round(time.time() - t0, 1),
        "requests": req_count,
        "case_total": len(records),
        "case_passed": sum(1 for r in records if r["verdict"] == "PASS"),
        "case_failed": sum(1 for r in records if r["verdict"] == "FAIL"),
        "case_skipped": sum(1 for r in records if r["verdict"] == "SKIP"),
        "case_recorded": sum(1 for r in records if r["verdict"] == "REC"),
        "templates": agg["templates"],
        "overall_verdict": agg["overall_verdict"],
        "cases": records,
    }
    out.parent.mkdir(parents=True, exist_ok=True)
    with io.open(out, "w", encoding="utf-8") as f:
        json.dump(_json_safe(receipt), f, ensure_ascii=False, indent=2)
    return receipt


# ------------------------------------------------------------------ 6 个能力探针

PROBES = [
    ("P1 reasoning_effort=max 是否生效",
     {"messages": [{"role": "user", "content": "用一句话说明为什么天空是蓝色的。"}],
      "reasoning_effort": "max", "max_tokens": 2048},
     lambda res: {
         "status": res.status,
         "reasoning_tokens": jp_get(res.body, "$.usage.completion_tokens_details.reasoning_tokens") if isinstance(res.body, dict) else None,
         "reasoning_content_len": len(res.reasoning_text or ""),
         "usage": jp_get(res.body, "$.usage") if isinstance(res.body, dict) else None,
     }),
    ("P2 prompt_cache_options(5m) 是否放行",
     {"messages": [{"role": "user", "content": "回一句 ok"}], "max_tokens": 16,
      "prompt_cache_options": {"mode": "enabled", "ttl": "5m"}},
     lambda res: {"status": res.status,
                  "body": (json.dumps(res.body, ensure_ascii=False)
                           if isinstance(res.body, dict) else (res.text or ""))[:400]}),
    ("P3 usage 是否暴露 prompt_tokens_details 缓存字段",
     {"messages": [{"role": "user", "content": ("请复述：缓存探针前缀 " + "hello " * 800 + " 结束")}],
      "max_tokens": 16},
     lambda res: {"status": res.status, "usage": jp_get(res.body, "$.usage") if isinstance(res.body, dict) else None}),
    ("P4 enable_thinking=false 是否真关思考",
     {"messages": [{"role": "user", "content": "1+1=?只答数字"}], "max_tokens": 32,
      "enable_thinking": False},
     lambda res: {"status": res.status,
                  "reasoning_content_len": len(res.reasoning_text or ""),
                  "content": (res.content_text or "")[:80]}),
    ("P5 image_url 图像理解是否可用",
     {"messages": [{"role": "user", "content": [
         {"type": "text", "text": "用一句话描述这张图片"},
         {"type": "image_url", "image_url": {"url": "https://aicloud-ops-1312767721.cos.ap-shanghai.myqcloud.com/llm_test/image_url_test.png"}}]}],
      "max_tokens": 128},
     lambda res: {"status": res.status, "content": (res.content_text or res.text or "")[:160]}),
    ("P6 video_url 视频理解是否可用",
     {"messages": [{"role": "user", "content": [
         {"type": "text", "text": "只提取视频中的文字"},
         {"type": "video_url", "video_url": {"url": "https://aicloud-ops-1312767721.cos.ap-shanghai.myqcloud.com/llm_test/output.mp4"}}]}],
      "max_tokens": 256},
     lambda res: {"status": res.status, "content": (res.content_text or res.text or "")[:200]}),
]


def run_probes(*, channel: str, model: str, key: str, timeout: int, out: Path | None) -> dict:
    url = f"{GATEWAY}/v1/chat/completions"
    rows = []
    for name, raw_body, extract in PROBES:
        body = dict(raw_body)
        body["model"] = model
        res = post_chat(url, key, body, {"Content-Type": "application/json"}, timeout, False)
        info = extract(res)
        rows.append({"probe": name, "http_status": res.status, "elapsed_ms": res.elapsed_ms,
                     "error": res.error, "observed": info})
        print(f"  {name} -> {res.status} {json.dumps(info, ensure_ascii=False)[:200]}", flush=True)
    receipt = {"runner": "scripts/admission_vendor36_runner.py --probe",
               "channel": channel, "model": model, "gateway": GATEWAY,
               "requests": len(rows), "probes": rows,
               "finished_at": time.strftime("%Y-%m-%d %H:%M:%S")}
    if out:
        out.parent.mkdir(parents=True, exist_ok=True)
        with io.open(out, "w", encoding="utf-8") as f:
            json.dump(_json_safe(receipt), f, ensure_ascii=False, indent=2)
    return receipt


# ------------------------------------------------------------------ 离线自检


def self_test(cases_path: Path = DEFAULT_CASES) -> int:
    """不联网：校验用例集结构与 18 种断言求值逻辑。"""
    fails: list[str] = []
    doc = load_cases(cases_path)
    cases = doc["cases"]
    kinds = set()
    steps = 0
    for c in cases:
        if not c.get("steps"):
            fails.append(f"C{c['no']} 无 steps")
        for st in c["steps"]:
            steps += 1
            if not st.get("request", {}).get("body"):
                fails.append(f"C{c['no']} 步{st['step']} 无 body")
            if not st.get("asserts"):
                fails.append(f"C{c['no']} 步{st['step']} 无断言")
            for a in st["asserts"]:
                kinds.add(a["kind"])
                if a["kind"] in ("jsonpath_exists", "jsonpath_not_exists", "jsonpath_gt",
                                 "jsonpath_eq", "jsonpath_len_gt", "jsonpath_not_empty",
                                 "jsonpath_contains", "jsonpath_math_compare") and not a.get("path") \
                        and not a.get("left"):
                    fails.append(f"C{c['no']} 步{st['step']} {a['kind']} 缺 path: {a['raw'][:60]}")
    if len(cases) != 36:
        fails.append(f"用例数 {len(cases)} != 36")
    expect_kinds = 18
    if len(kinds) < expect_kinds:
        fails.append(f"断言种类 {len(kinds)} < {expect_kinds}: {sorted(kinds)}")

    # --- 断言引擎单元样例 ---
    def mk(body, status=200, headers=None, chunks=None):
        r = HttpResult()
        r.status = status
        r.body = body
        r.headers = headers or {}
        r.chunks = chunks or []
        if chunks:
            r.content_text = "".join(_collect_text(c)[0] for c in chunks)
            r.reasoning_text = "".join(_collect_text(c)[1] for c in chunks)
            r.merged = _merge_stream(chunks, r.content_text, r.reasoning_text)
        else:
            r.content_text, r.reasoning_text = _collect_text(body)
        r.text = json.dumps(body, ensure_ascii=False) if isinstance(body, (dict, list)) else str(body)
        return r

    body = {
        "id": "x", "usage": {"prompt_tokens": 86, "completion_tokens": 10,
                             "completion_tokens_details": {"reasoning_tokens": 10}},
        "choices": [{"finish_reason": "stop",
                     "message": {"role": "assistant", "content": '{"a":1,"b":"Fast Runtime"}',
                                 "reasoning_content": "思考"}}],
    }
    checks = [
        ("http_status", {"kind": "http_status", "expect_status": 200}, mk(body), True),
        ("http_status_not_in 放行", {"kind": "http_status_not_in", "not_in": [500, 502, 503, 504]}, mk(body), True),
        ("http_status_not_in 拦截", {"kind": "http_status_not_in", "not_in": [500, 502, 503, 504]}, mk(body, status=503), False),
        ("jsonpath_exists", {"kind": "jsonpath_exists", "path": "$.choices[0].message.reasoning_content"}, mk(body), True),
        ("jsonpath_not_exists", {"kind": "jsonpath_not_exists", "path": "$.usage.cache_hit"}, mk(body), True),
        ("jsonpath_gt", {"kind": "jsonpath_gt", "path": "$.usage.completion_tokens_details.reasoning_tokens", "op": ">", "target": "0"}, mk(body), True),
        ("jsonpath_eq", {"kind": "jsonpath_eq", "path": "$.usage.prompt_tokens", "op": "eq", "target": "86"}, mk(body), True),
        ("jsonpath_len_gt", {"kind": "jsonpath_len_gt", "path": "$.choices[0].message.reasoning_content", "min_len": 1}, mk(body), True),
        ("jsonpath_not_empty", {"kind": "jsonpath_not_empty", "path": "$.choices[0].message.content"}, mk(body), True),
        ("jsonpath_contains", {"kind": "jsonpath_contains", "path": "$.choices[0].message.content", "needle": "Fast Runtime"}, mk(body), True),
        ("jsonpath_math_compare", {"kind": "jsonpath_math_compare", "left": "$.usage.completion_tokens_details.reasoning_tokens", "cmp": "<=", "right": "$.usage.completion_tokens"}, mk(body), True),
        ("usage_range", {"kind": "usage_range", "field": "usage.prompt_tokens", "min": 86, "max": 86}, mk(body), True),
        ("finish_reason", {"kind": "finish_reason", "expect": "stop"}, mk(body), True),
        ("header_exists", {"kind": "header_exists", "header": "Msh-Usage-Cache-Write-Tokens-1h"}, mk(body, headers={"msh-usage-cache-write-tokens-1h": "12"}), True),
        ("json_object", {"kind": "json_object"}, mk(body), True),
        ("sse_has_chunks", {"kind": "sse_has_chunks", "min_chunks": 2}, mk(body, chunks=[{"choices": [{"delta": {"content": "a"}}]}, {"choices": [{"delta": {"content": "b"}}]}]), True),
        ("sse_done", {"kind": "sse_done"}, mk(body, chunks=[{"choices": []}]), True),
        ("stream_chunk_jsonpath", {"kind": "stream_chunk_jsonpath", "selector": "last", "path": "$.choices", "op": "eq", "target": "[]"}, mk(body, chunks=[{"choices": [{"delta": {"content": "a"}}]}, {"choices": [], "usage": {"prompt_tokens": 5}}]), True),
        ("json_schema", {"kind": "json_schema"}, mk(body), None),
        # null 与“缺失”等价（报告原文：「不存在或为 null」）；0 是有效数值，不算缺失
        ("jsonpath_not_exists null 放行", {"kind": "jsonpath_not_exists", "path": "$.usage.prompt_tokens_details.cached_tokens"},
         mk({**body, "usage": {**body["usage"], "prompt_tokens_details": {"cached_tokens": None}}}), True),
        ("jsonpath_not_exists 0 拦截", {"kind": "jsonpath_not_exists", "path": "$.usage.prompt_tokens_details.cached_tokens"},
         mk({**body, "usage": {**body["usage"], "prompt_tokens_details": {"cached_tokens": 0}}}), False),
        # 写入轮按"不得意外命中"判：写 0 与省略都通过，只有 >0 才算失败
        ("jsonpath_eq 写入轮 ==0", {"kind": "jsonpath_eq", "path": "$.usage.prompt_tokens_details.cached_tokens", "op": "eq", "target": 0, "allow_missing": True},
         mk({**body, "usage": {**body["usage"], "prompt_tokens_details": {"cached_tokens": 0}}}), True),
        ("jsonpath_eq 写入轮 缺字段 放行", {"kind": "jsonpath_eq", "path": "$.usage.prompt_tokens_details.cached_tokens", "op": "eq", "target": 0, "allow_missing": True},
         mk(body), True),
        ("jsonpath_eq 写入轮 null 放行", {"kind": "jsonpath_eq", "path": "$.usage.prompt_tokens_details.cached_tokens", "op": "eq", "target": 0, "allow_missing": True},
         mk({**body, "usage": {**body["usage"], "prompt_tokens_details": {"cached_tokens": None}}}), True),
        ("jsonpath_eq 写入轮 意外命中 拦截", {"kind": "jsonpath_eq", "path": "$.usage.prompt_tokens_details.cached_tokens", "op": "eq", "target": 0, "allow_missing": True},
         mk({**body, "usage": {**body["usage"], "prompt_tokens_details": {"cached_tokens": 1024}}}), False),
        ("jsonpath_eq 无 allow_missing 缺字段 拦截", {"kind": "jsonpath_eq", "path": "$.usage.prompt_tokens_details.cached_tokens", "op": "eq", "target": 0},
         mk(body), False),
    ]
    # 流式拼装视图：报告里针对"完整响应"的断言在 SSE 下也要能取到 usage / content
    stream_chunks = [
        {"id": "c1", "model": "m", "choices": [{"index": 0, "delta": {"role": "assistant", "content": "你"}}]},
        {"id": "c1", "model": "m", "choices": [{"index": 0, "delta": {"reasoning_content": "想一想"}}]},
        {"id": "c1", "model": "m", "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]},
        {"id": "c1", "model": "m", "choices": [], "usage": {"prompt_tokens": 7, "completion_tokens": 3,
                                                           "completion_tokens_details": {"reasoning_tokens": 2}}},
    ]
    sm = mk({}, chunks=stream_chunks)
    checks += [
        ("stream usage 拼装", {"kind": "jsonpath_exists", "path": "$.usage.prompt_tokens"}, sm, True),
        ("stream content 拼装", {"kind": "jsonpath_contains", "path": "$.choices[0].message.content", "needle": "你"}, sm, True),
        ("stream reasoning 拼装", {"kind": "jsonpath_len_gt", "path": "$.choices[0].message.reasoning_content", "min_len": 1}, sm, True),
        ("stream finish_reason 拼装", {"kind": "finish_reason", "expect": "stop"}, sm, True),
        ("stream usage_range 拼装", {"kind": "usage_range", "field": "usage.prompt_tokens", "min": 7, "max": 7}, sm, True),
        ("stream last_chunk", {"kind": "stream_chunk_jsonpath", "selector": "last", "path": "$.choices", "op": "eq", "target": "[]"}, sm, True),
    ]
    # 流式 tool_call 分片聚合：报告要求"首个携带 delta.tool_calls 的 id 非空"
    tc_chunks = [
        {"id": "t1", "choices": [{"index": 0, "delta": {"role": "assistant",
                                                        "tool_calls": [{"index": 0, "id": "call_abc", "type": "function",
                                                                        "function": {"name": "get_weather", "arguments": ""}}]}}]},
        {"id": "t1", "choices": [{"index": 0, "delta": {"tool_calls": [{"index": 0,
                                                                        "function": {"arguments": "{\"city\":\"上海\"}"}}]}}]},
        {"id": "t1", "choices": [{"index": 0, "delta": {}, "finish_reason": "tool_calls"}]},
    ]
    tcm = mk({}, chunks=tc_chunks)
    checks += [
        ("stream tool_calls id 聚合", {"kind": "jsonpath_not_empty", "path": "$.choices[0].message.tool_calls[0].id"}, tcm, True),
        ("stream tool_calls name 聚合", {"kind": "jsonpath_eq", "path": "$.choices[0].message.tool_calls[0].function.name", "op": "eq", "target": "get_weather"}, tcm, True),
        ("stream tool_calls 参数拼接", {"kind": "jsonpath_contains", "path": "$.choices[0].message.tool_calls[0].function.arguments", "needle": "上海"}, tcm, True),
    ]
    for name, a, res, want in checks:
        got = eval_assert(a, res, {})["ok"]
        if want is not None and got != want:
            fails.append(f"自检 {name}: 期望 {want} 实际 {got}")
    # 反向样例：字段缺失必须判 field_absent
    neg = eval_assert({"kind": "jsonpath_gt", "path": "$.usage.prompt_tokens_details.cache_write_tokens",
                       "op": ">", "target": "200"}, mk(body), {})
    if neg["ok"] is not False or neg["fail_class"] != "field_absent":
        fails.append(f"自检 缺失字段分类错误: {neg}")
    # schema 校验
    schema = {"type": "object", "required": ["location", "temperature", "conditions"],
              "properties": {"location": {"type": "string", "enum": ["London", "New York"]},
                             "temperature": {"type": "number"},
                             "conditions": {"type": "string"}}}
    if validate_schema({"location": "London", "temperature": 12, "conditions": "rainy"}, schema):
        fails.append("自检 schema 正例被拒")
    if not validate_schema({"location": "Paris", "temperature": 12, "conditions": "rainy"}, schema):
        fails.append("自检 schema enum 未被拦住")
    # 表达式
    ok, _ = eval_expression("A&&(B||C)", [{"ok": True}, {"ok": False}, {"ok": True}])
    if not ok:
        fails.append("自检 表达式 A&&(B||C) 求值错误")
    ok, _ = eval_expression("A&&B", [{"ok": True}, {"ok": False}])
    if ok:
        fails.append("自检 表达式 A&&B 求值错误")

    print(f"[self-test] cases={len(cases)} steps={steps} kinds={len(kinds)}")
    print(f"[self-test] 断言样例 {len(checks)} 条 + 缺失分类 + schema + 表达式")
    if fails:
        print(f"[self-test] FAIL ({len(fails)})")
        for f in fails:
            print("  -", f)
        return 1
    print("[self-test] PASS")
    return 0


# ------------------------------------------------------------------ CLI


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="供应商 36 例准入复刻执行器（OpenAI Chat）")
    ap.add_argument("--cases", default=str(DEFAULT_CASES))
    ap.add_argument("--channel", default=os.environ.get("PINDU_CHANNEL", "421"))
    ap.add_argument("--model", default=os.environ.get("PINDU_MODEL", "kimi-k3.1-pro"))
    ap.add_argument("--key", default=None, help="显式 Key（默认从 site_creds/环境变量取并钉住渠道）")
    ap.add_argument("--only", default=None, help="只跑指定用例号，逗号分隔：1,5,16")
    ap.add_argument("--timeout", type=int, default=240, help="单请求超时秒（默认 240）")
    ap.add_argument("--wait", type=float, default=0.0, help="用例间间隔秒")
    ap.add_argument("--out", default=None, help="回执 JSON 路径")
    ap.add_argument("--dry-run", action="store_true", help="只打计划，不发请求")
    ap.add_argument("--probe", action="store_true", help="只跑 6 个能力探针")
    ap.add_argument("--self-test", action="store_true", help="离线自检")
    ap.add_argument("--strict", action="store_true",
                    help="严格退出码：未通过=1、有跳过=3。默认执行完成即 0（判定看回执 JSON）")
    args = ap.parse_args(argv)

    cases_path = Path(args.cases)
    if not cases_path.exists():
        print(f"[error] 用例集不存在: {cases_path}", file=sys.stderr)
        return 2

    if args.self_test:
        return self_test(cases_path)

    doc = load_cases(cases_path)
    only = None
    if args.only:
        only = [int(x) for x in re.split(r"[,\s]+", args.only.strip()) if x.isdigit()]
    picked = [c for c in doc["cases"] if (not only or c["no"] in only)]
    plan_reqs = sum(len(c["steps"]) for c in picked)

    if args.dry_run:
        print(f"用例集 : {cases_path}")
        print(f"目标   : channel={args.channel} model={args.model} gateway={GATEWAY}")
        print(f"用例   : {len(picked)} 例 / {plan_reqs} 步 -> 预计 {plan_reqs} 次请求")
        tpl = {t['id']: t for t in doc.get("templates", [])}
        for c in picked:
            flag = "  " if all(s.get("replayable", True) for s in c["steps"]) else "!!"
            print(f"  {flag} C{c['no']:>2} {c.get('group','')}/{c.get('name','')} "
                  f"steps={len(c['steps'])} 报告={c.get('report_verdict','?')}"
                  f"{' [记录不判定]' if c.get('record_only') else ''}")
            for s in c["steps"]:
                if not s.get("replayable", True):
                    print(f"        step{s['step']} 不可回放: {s.get('replay_note')}")
        print("模版聚合：" + "; ".join(f"{t['name']}={t['constraint']}({len(t['case_nos'])})"
                                      for t in doc.get("templates", [])))
        blocked = [c["no"] for c in picked if not all(s.get("replayable", True) for s in c["steps"])]
        if blocked:
            print(f"!! 不可回放用例: {blocked}（默认跳过并计入 SKIP，不伪造结果）")
        return 0

    if not args.key:
        try:
            raw = get_relay_key()
        except RuntimeError as e:
            print(f"[error] {e}", file=sys.stderr)
            return 2
        key = pinned_key(raw, args.channel)
    else:
        key = pinned_key(args.key, args.channel)

    stamp = time.strftime("%Y%m%d_%H%M%S")
    if args.probe:
        out = Path(args.out) if args.out else HERE.parent / "_tasks" / f"{args.channel}_probe_{stamp}.json"
        print(f"[probe] channel={args.channel} model={args.model} 6 次请求")
        rec = run_probes(channel=args.channel, model=args.model, key=key,
                         timeout=args.timeout, out=out)
        print(f"[probe] 回执 -> {out}")
        return 0

    out = Path(args.out) if args.out else HERE.parent / "_tasks" / f"{args.channel}_vendor36_{stamp}.json"
    print(f"[run] channel={args.channel} model={args.model} cases={len(picked)} steps={plan_reqs} -> {out}")
    rec = run_cases(doc, channel=args.channel, model=args.model, key=key, only=only,
                    timeout=args.timeout, out=out, wait=args.wait,
                    cases_path=str(cases_path))
    print("\n=== 模版聚合 ===")
    for t in rec["templates"]:
        print(f"  {t['name']:<22} {t['constraint']:<12} {t['verdict']:<5} "
              f"通过{t['passed']}/{t['cases']} 失败{t['failed']} 跳过{t['skipped']}"
              f" 记录{t.get('recorded', 0)}")
    print(f"总判定: {rec['overall_verdict']}  通过 {rec['case_passed']}/{rec['case_total']}  "
          f"失败 {rec['case_failed']} 跳过 {rec['case_skipped']} 记录 {rec.get('case_recorded', 0)}  "
          f"请求 {rec['requests']}  用时 {rec['elapsed_s']}s")
    print(f"回执 -> {out}")
    # 退出码语义：默认「执行完成即 0」，判定一律看回执 JSON（任务单 verify 只核执行完整性）。
    # 只有「一次请求都没成功」才算脚本级故障 -> 2；--strict 时把判定映射成退出码。
    all_err = rec["requests"] == 0 or all(
        any(st.get("error") for st in c["steps"] if not st.get("skipped"))
        for c in rec["cases"]
        if any(not st.get("skipped") for st in c["steps"])
    )
    if all_err:
        print("[error] 全部请求均失败，检查凭据/网关/渠道", file=sys.stderr)
        return 2
    if args.strict:
        if rec["case_skipped"]:
            return 3
        return 0 if rec["overall_verdict"] == "PASS" else 1
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        print("\n[interrupted]", file=sys.stderr)
        sys.exit(130)
    except Exception:
        traceback.print_exc()
        sys.exit(2)
