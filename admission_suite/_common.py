#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""准入补测套件 · 公共层。

约束：
  · 零第三方依赖（urllib），换机器直接能跑
  · 不打日志刷屏：一条用例一行，详细观测进 JSON 回执
  · 凭据只从 --key 或环境变量取，绝不写进回执与 stdout

统一用法（各补测脚本都继承这套参数）：
    python admission_suite/a3_multi_turn.py --url <GATEWAY>/v1 --model <MODEL>
    python admission_suite/a3_multi_turn.py --dry-run          # 只列用例计划
    python admission_suite/a3_multi_turn.py --self-test        # 不联网，校验用例表
    python admission_suite/a3_multi_turn.py --only A3-02       # 单跑一条
"""

from __future__ import annotations

import argparse
import json
import os
import socket
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

DEFAULT_TIMEOUT = 120


# ── 上下文 ────────────────────────────────────────────────────────────────────
class Ctx:
    def __init__(self, base: str, key: str, model: str, timeout: int = DEFAULT_TIMEOUT):
        self.base = base.rstrip("/")
        self.key = key
        self.model = model
        self.timeout = timeout

    def url(self, path: str) -> str:
        return f"{self.base}/{path.lstrip('/')}"

    def headers(self, extra: dict | None = None) -> dict:
        h = {"Authorization": f"Bearer {self.key}", "Content-Type": "application/json"}
        h.update(extra or {})
        return h


class CaseFail(Exception):
    """用例判定为不通过。"""


def need(cond, msg: str):
    if not cond:
        raise CaseFail(msg)


# ── HTTP ─────────────────────────────────────────────────────────────────────
def post_json(ctx: Ctx, path: str, payload: dict, timeout: int | None = None,
              headers: dict | None = None) -> tuple[int, dict | str]:
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(ctx.url(path), data=body, method="POST",
                                 headers=ctx.headers(headers))
    return _do(req, timeout or ctx.timeout)


def get_json(ctx: Ctx, path: str, timeout: int | None = None) -> tuple[int, dict | str]:
    req = urllib.request.Request(ctx.url(path), method="GET", headers=ctx.headers())
    return _do(req, timeout or ctx.timeout)


def delete_json(ctx: Ctx, path: str, timeout: int | None = None) -> tuple[int, dict | str]:
    req = urllib.request.Request(ctx.url(path), method="DELETE", headers=ctx.headers())
    return _do(req, timeout or ctx.timeout)


def post_multipart(ctx: Ctx, path: str, fields: dict, files: dict,
                   timeout: int | None = None) -> tuple[int, dict | str]:
    """fields: str->str；files: name->(filename, bytes)。手搓 multipart，避免依赖 requests。"""
    boundary = "----dsh" + str(int(time.time() * 1000))
    out = bytearray()
    for k, v in fields.items():
        out += f"--{boundary}\r\nContent-Disposition: form-data; name=\"{k}\"\r\n\r\n{v}\r\n".encode()
    for k, (fn, data) in files.items():
        out += (f"--{boundary}\r\nContent-Disposition: form-data; name=\"{k}\"; "
                f"filename=\"{fn}\"\r\nContent-Type: application/octet-stream\r\n\r\n").encode()
        out += data + b"\r\n"
    out += f"--{boundary}--\r\n".encode()
    req = urllib.request.Request(ctx.url(path), data=bytes(out), method="POST",
                                 headers={"Authorization": f"Bearer {ctx.key}",
                                          "Content-Type": f"multipart/form-data; boundary={boundary}"})
    return _do(req, timeout or ctx.timeout)


RETRY_STATUS = {429, 502, 503, 504}       # 并发打满时上游会回 429，属于"没测到"而不是"失败"
RETRIES = int(os.environ.get("ADMISSION_RETRIES", "3"))
RETRY_WAIT = [2, 4, 8, 15]

# 最近一次响应的关键响应头。报告里要贴「关键响应头」，但不值得为一个字段改所有调用点的返回值，
# 所以在 _do 里就地留档，脚本跑完一步读一次即可。
KEEP_HEADERS = (
    "content-type", "x-request-id", "x-oneapi-request-id", "request-id",
    "x-ratelimit-limit-requests", "x-ratelimit-remaining-requests",
    "x-ratelimit-limit-tokens", "x-ratelimit-remaining-tokens",
    "retry-after", "openai-processing-ms", "server",
)
LAST_HEADERS: dict[str, str] = {}


def _grab(headers) -> None:
    LAST_HEADERS.clear()
    if headers is None:
        return
    for k, v in headers.items():
        if k.lower() in KEEP_HEADERS:
            LAST_HEADERS[k.lower()] = str(v)


def _do(req: urllib.request.Request, timeout: int) -> tuple[int, dict | str]:
    """429/5xx 按指数退避重试（Retry-After 优先），重试耗尽才把状态码交给判据。"""
    attempt = 0
    while True:
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                _grab(getattr(r, "headers", None))
                raw = r.read()
                return r.status, _maybe_json(raw)
        except urllib.error.HTTPError as e:
            _grab(getattr(e, "headers", None))
            raw = e.read()
            if e.code in RETRY_STATUS and attempt < RETRIES:
                wait = RETRY_WAIT[min(attempt, len(RETRY_WAIT) - 1)]
                try:
                    wait = max(wait, int(float(e.headers.get("Retry-After") or 0)))
                except (TypeError, ValueError):
                    pass
                time.sleep(min(wait, 30))
                attempt += 1
                continue
            return e.code, _maybe_json(raw)
        except (urllib.error.URLError, socket.timeout, TimeoutError) as e:
            if attempt < RETRIES:
                time.sleep(RETRY_WAIT[min(attempt, len(RETRY_WAIT) - 1)])
                attempt += 1
                continue
            raise CaseFail(f"网络层失败：{type(e).__name__} {e}") from e


def _maybe_json(raw: bytes):
    txt = raw.decode("utf-8", "replace")
    try:
        return json.loads(txt)
    except Exception:
        return txt


def stream_sse(ctx: Ctx, path: str, payload: dict, max_events: int = 200,
               abort_after: int | None = None, headers: dict | None = None):
    """读 SSE。返回 (events, meta)；abort_after=N 时读到第 N 个事件就主动断连（模拟掉线）。"""
    payload = dict(payload)
    payload["stream"] = True
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(ctx.url(path), data=body, method="POST",
                                 headers=ctx.headers({"Accept": "text/event-stream", **(headers or {})}))
    events: list[dict] = []
    meta = {"aborted": False, "status": None, "first_chunk_ms": None, "chunk_times": []}
    t0 = time.time()
    try:
        with urllib.request.urlopen(req, timeout=ctx.timeout) as r:
            meta["status"] = r.status
            buf = b""
            for line in r:
                if not line.strip():
                    continue
                buf += line
                if not buf.endswith(b"\n"):
                    continue
                text = buf.decode("utf-8", "replace").strip()
                buf = b""
                if not text.startswith("data:"):
                    continue
                data = text[5:].strip()
                if data == "[DONE]":
                    break
                try:
                    obj = json.loads(data)
                except Exception:
                    obj = {"_raw": data[:200]}
                now = time.time()
                if meta["first_chunk_ms"] is None:
                    meta["first_chunk_ms"] = round((now - t0) * 1000, 1)
                meta["chunk_times"].append(round((now - t0) * 1000, 1))
                events.append(obj)
                if abort_after and len(events) >= abort_after:
                    meta["aborted"] = True
                    break
                if len(events) >= max_events:
                    break
    except urllib.error.HTTPError as e:
        meta["status"] = e.code
        return events, meta | {"error": e.read().decode("utf-8", "replace")[:400]}
    except (urllib.error.URLError, socket.timeout, TimeoutError) as e:
        meta["error"] = f"{type(e).__name__} {e}"
    return events, meta


def last_event_id(events: list[dict]) -> str | None:
    for ev in reversed(events):
        for k in ("id", "event_id", "seq", "sequence"):
            if isinstance(ev, dict) and ev.get(k) is not None:
                return str(ev[k])
        ch = (ev.get("choices") or [{}])[0] if isinstance(ev, dict) else {}
        if isinstance(ch, dict) and ch.get("index") is not None and ev.get("id"):
            return str(ev["id"])
    return events[-1].get("id") if events and isinstance(events[-1], dict) else None


# ── 文本抽取（各家响应结构差异大，统一退化处理）──────────────────────────────
def text_of(payload) -> str:
    if not isinstance(payload, dict):
        return ""
    parts = []
    for ch in payload.get("choices") or []:
        msg = ch.get("message") or ch.get("delta") or {}
        c = msg.get("content")
        if isinstance(c, str):
            parts.append(c)
        elif isinstance(c, list):
            parts += [p.get("text", "") for p in c if isinstance(p, dict)]
        for tc in msg.get("tool_calls") or []:
            parts.append(json.dumps(tc.get("function", {}), ensure_ascii=False))
    if isinstance(payload.get("output_text"), str):
        parts.append(payload["output_text"])
    for item in payload.get("output") or []:
        if isinstance(item, dict) and isinstance(item.get("content"), list):
            parts += [c.get("text", "") for c in item["content"] if isinstance(c, dict)]
    return "".join(parts)


def usage_of(payload) -> dict:
    if isinstance(payload, dict):
        return payload.get("usage") or {}
    return {}


def msg(role: str, content) -> dict:
    return {"role": role, "content": content}


# ── 执行框架 ──────────────────────────────────────────────────────────────────
def build_parser(desc: str) -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(description=desc)
    ap.add_argument("--url", default=os.environ.get("ADMISSION_BASE_URL", ""),
                    help="网关地址，如 http://127.0.0.1:3000/v1")
    ap.add_argument("--key", default="", help="API Key（也可用环境变量，别写在命令行历史里）")
    ap.add_argument("--model", default=os.environ.get("ADMISSION_MODEL", "kimi-k3.1-pro"))
    ap.add_argument("--only", default="", help="只跑指定编号，逗号分隔")
    ap.add_argument("--timeout", type=int, default=DEFAULT_TIMEOUT)
    ap.add_argument("--out", default="", help="回执 JSON 路径")
    ap.add_argument("--dry-run", action="store_true", help="只列计划，不发请求")
    ap.add_argument("--self-test", action="store_true", help="不联网，校验用例表")
    return ap


def resolve_key(arg_key: str) -> str:
    # 先看 --key / 显式参数，再看环境变量：ADMISSION_* 优先，其次 Jenkins 注入的通用名
    # （Jenkinsfile 的 credentialEnv() 给子进程的是 NEWAPI_ADMIN_KEY / API_COMPAT_KEY / K3_KEY）
    for env in ("ADMISSION_API_KEY", "KIMI_API_KEY", "MOONSHOT_API_KEY", "API_KEY",
                "NEWAPI_ADMIN_KEY", "API_COMPAT_KEY", "K3_KEY"):
        if os.environ.get(env):
            return os.environ[env]
    return arg_key


def selftest(script: str, cases: list[tuple[str, str, object]]) -> int:
    fails = []
    ids = [c[0] for c in cases]
    if len(set(ids)) != len(ids):
        fails.append(f"编号重复：{ids}")
    for cid, title, fn in cases:
        if not callable(fn):
            fails.append(f"{cid} 不可调用")
        if not title.strip():
            fails.append(f"{cid} 没写标题")
        if not cid or not cid[0].isalpha():
            fails.append(f"{cid} 编号格式不对")
    print(f"{script}：{len(cases)} 条用例 → " + ", ".join(ids))
    if fails:
        for f in fails:
            print("FAIL", f)
        return 1
    print("SELFTEST PASS")
    return 0


def run(script: str, cases: list[tuple[str, str, object]], argv: list[str] | None = None) -> int:
    args = build_parser(script).parse_args(argv)
    if args.self_test:
        return selftest(script, cases)

    picked = [c for c in cases
              if not args.only or c[0] in {x.strip() for x in args.only.split(",") if x.strip()}]
    if not picked:
        print(f"--only 没匹配到用例；可用：{', '.join(c[0] for c in cases)}")
        return 2

    if args.dry_run:
        print(f"{script}：计划 {len(picked)} 条（dry-run，不发请求）")
        for cid, title, _ in picked:
            print(f"  ⊘ {cid:8s} {title}")
        return 0

    key = resolve_key(args.key)
    if not args.url:
        print("缺 --url（或用 ADMISSION_BASE_URL）")
        return 2
    if not key:
        print("缺凭据：用 --key 或 ADMISSION_API_KEY 环境变量")
        return 2

    ctx = Ctx(args.url, key, args.model, args.timeout)
    t_all = time.time()
    results = []
    for cid, title, fn in picked:
        t0 = time.time()
        try:
            detail = fn(ctx) or ""
            rec = {"id": cid, "title": title, "verdict": "PASS", "detail": str(detail)}
            mark = "✓"
        except CaseFail as e:
            rec = {"id": cid, "title": title, "verdict": "FAIL", "detail": str(e)}
            mark = "✗"
        except Exception as e:  # 未预料的异常也算 ERROR，不中断后续用例
            rec = {"id": cid, "title": title, "verdict": "ERROR",
                   "detail": f"{type(e).__name__}: {e}"}
            mark = "!"
        rec["seconds"] = round(time.time() - t0, 2)
        results.append(rec)
        print(f"  {mark} {cid:8s} {title[:46]:46s} {rec['seconds']:6.2f}s  {rec['detail'][:90]}")

    counts = {}
    for r in results:
        counts[r["verdict"]] = counts.get(r["verdict"], 0) + 1
    print(f"\n{script} 汇总 {counts} 用时 {time.time()-t_all:.1f}s")

    if args.out:
        payload = {"script": script, "model": ctx.model, "base": ctx.base,
                   "counts": counts, "cases": results}
        with open(args.out, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False, indent=2)
        print(f"回执 {args.out}")

    return 0 if counts.get("FAIL", 0) == 0 and counts.get("ERROR", 0) == 0 else 1


if __name__ == "__main__":
    print(__doc__)
    sys.exit(0)
