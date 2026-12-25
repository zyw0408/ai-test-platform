#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""probe_kimi_k31pro_8items.py — kimi-k3.1-pro 8 项厂商扩展/契约测试项。

设计目标（对应验收报告 8 条缺陷）：
  I1 预填充续写 partial=true + 长前缀（chat, 非流式）
  I2 非流式响应体传输截断（Content-Length 与实际字节不符 / JSON 不可解析）
  I3 status=incomplete 时 completed_at 必须为 null
  I4 usage 一致性：reasoning_tokens <= output_tokens，input+output == total
  I5 include=[reasoning.encrypted_content] 时 reasoning 项必须带 encrypted_content
  I6 tool_choice=required 与指名 function 选择、工具回传轮
  I7 prompt_cache_key 重复请求缓存命中稳定性
  I8 /v1/conversations 创建 + 会话续接

每个用例：run() 发请求并原样留存（请求头/请求体/响应头/响应原文/字节数/SSE 逐行到达时刻），
judge() 只看已留存数据判定 PASS / FAIL / OBSERVE / ERROR / BLOCKED。
多轮（默认 2 轮）逐用例比对 sig，不一致判 UNSTABLE 并保留两轮全部原文。

凭据：命令行永不出现 Key。官方站点读 .secrets/moonshot_official.env 的 MOONSHOT_API_KEY
（或环境变量），渠道站点走 scripts/site_creds.py 的 token + "-<渠道号>"。

用法：
  python scripts/probe_kimi_k31pro_8items.py --self-test
  python scripts/probe_kimi_k31pro_8items.py --target official --dry-run
  python scripts/probe_kimi_k31pro_8items.py --target official --rounds 2
  python scripts/probe_kimi_k31pro_8items.py --target 737 --rounds 2
  python scripts/probe_kimi_k31pro_8items.py --compare _tasks/kimi_8items/official.json _tasks/kimi_8items/737.json
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
import traceback
import urllib.error
import urllib.request
import uuid
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

try:
    import site_creds  # noqa: E402
except Exception:  # pragma: no cover
    site_creds = None

DEFAULT_MODEL = "kimi-k3.1-pro"
OFFICIAL_ENV_FILE = ROOT / ".secrets" / "moonshot_official.env"
OUT_DIR = ROOT / "_tasks" / "kimi_8items"
STREAM_CAP_BYTES = 8 * 1024 * 1024

VERDICTS = ("PASS", "FAIL", "OBSERVE", "ERROR", "BLOCKED")


def now_iso() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


# ---------------------------------------------------------------- 凭据与脱敏

def load_env_file(path: Path) -> dict:
    env = {}
    if not path.exists():
        return env
    for raw in path.read_text(encoding="utf-8", errors="replace").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        env[k.strip()] = v.strip().strip('"').strip("'")
    return env


def mask_key(key: str) -> str:
    if not key:
        return "<empty>"
    if len(key) <= 12:
        return key[:3] + "***"
    return f"{key[:6]}...{key[-4:]}(len={len(key)})"


def resolve_target(args) -> dict:
    """返回 {target, base_url, key, channel, site, model, key_source}。"""
    model = args.model or DEFAULT_MODEL
    if args.target == "official":
        game = load_env_file(Path(args.key_file) if args.key_file else OFFICIAL_ENV_FILE)
        key = os.environ.get("MOONSHOT_API_KEY") or game.get("MOONSHOT_API_KEY", "")
        base = args.base_url or os.environ.get("MOONSHOT_BASE_URL") or game.get("MOONSHOT_BASE_URL") or "https://api.moonshot.cn"
        if not key:
            raise SystemExit("缺少官方 Key：请填写 .secrets/moonshot_official.env 的 MOONSHOT_API_KEY")
        return {"target": "official", "base_url": base.rstrip("/"), "key": key, "channel": None,
                "site": "official", "model": model, "key_source": "MOONSHOT_API_KEY"}
    # 渠道站点（如 737）
    if site_creds is None:
        raise SystemExit("缺少 scripts/site_creds.py")
    site = args.site or "global"
    token = site_creds.resolve(site, "token")
    if not token:
        raise SystemExit(f"缺少 {site} 站 token（环境变量或 .secrets/sites.env）")
    channel = str(args.channel or args.target)
    base = (args.base_url or site_creds.base_url(site)).rstrip("/")
    return {"target": args.target, "base_url": base, "key": f"{token}-{channel}", "channel": channel,
            "site": site, "model": model, "key_source": f"site_creds:{site}:token+{channel}"}


# ---------------------------------------------------------------- HTTP 采集

class Resp:
    def __init__(self, label, method, url, req_headers, req_body):
        self.label = label
        self.method = method
        self.url = url
        self.req_headers = req_headers
        self.req_body = req_body
        self.status = None
        self.headers = {}
        self.raw = b""
        self.elapsed_ms = None
        self.ttfb_ms = None
        self.error = None
        self.sse = []          # [{t_ms, event, data}]

    @property
    def text(self) -> str:
        return self.raw.decode("utf-8", "replace")

    def header(self, name):
        return self.headers.get(name.lower())

    @property
    def content_length(self):
        v = self.header("content-length")
        return int(v) if v and str(v).isdigit() else None

    @property
    def received_bytes(self) -> int:
        return len(self.raw)

    def json(self):
        try:
            return json.loads(self.text)
        except Exception:
            return None

    def to_record(self, full_raw: bool) -> dict:
        return {
            "label": self.label,
            "method": self.method,
            "url": self.url,
            "request_headers": {k: ("<redacted>" if k.lower() == "authorization" else v)
                                for k, v in self.req_headers.items()},
            "request_body": self.req_body,
            "response": {
                "status": self.status,
                "headers": self.headers,
                "content_length_header": self.content_length,
                "received_bytes": self.received_bytes,
                "elapsed_ms": self.elapsed_ms,
                "ttfb_ms": self.ttfb_ms,
                "json_parse_ok": self.json() is not None,
                "raw_text": self.text if full_raw else self.text[:4000],
                "sse_events": self.sse[:20000],
                "error": self.error,
            },
        }


class Recorder:
    def __init__(self, base_url: str, key: str, timeout: float, offline: bool = False):
        self.base_url = base_url
        self.key = key
        self.timeout = timeout
        self.offline = offline
        self.resps = []

    def url_for(self, path: str) -> str:
        base = self.base_url.rstrip("/")
        p = path if path.startswith("/") else "/" + path
        if base.endswith("/v1") and p.startswith("/v1"):
            return base + p[3:]
        return base + p

    def call(self, label: str, method: str, path: str, body=None, stream: bool = False) -> Resp:
        url = self.url_for(path)
        headers = {
            "Content-Type": "application/json",
            "Accept": "text/event-stream" if stream else "application/json",
            "Accept-Encoding": "identity",
            "User-Agent": "pindu-8items-probe/1.0",
            "Authorization": f"Bearer {self.key}",
        }
        data = json.dumps(body, ensure_ascii=False).encode("utf-8") if body is not None else None
        r = Resp(label, method, url, headers, body)
        self.resps.append(r)

        if self.offline:
            r.status = 200
            r.headers = {"content-type": "application/json"}
            r.raw = b'{"id":"offline","offline":true}'
            r.elapsed_ms = 0
            r.ttfb_ms = 0
            return r

        req = urllib.request.Request(url, data=data, headers=headers, method=method)
        t0 = time.perf_counter()
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                r.status = resp.status
                r.headers = {k.lower(): v for k, v in resp.headers.items()}
                if stream:
                    self._read_stream(r, resp, t0)
                else:
                    r.raw = resp.read()
                r.elapsed_ms = round((time.perf_counter() - t0) * 1000, 1)
        except urllib.error.HTTPError as e:
            r.status = e.code
            r.headers = {k.lower(): v for k, v in (e.headers or {}).items()}
            try:
                r.raw = e.read()
            except Exception:
                r.raw = b""
            r.elapsed_ms = round((time.perf_counter() - t0) * 1000, 1)
        except Exception as e:  # 网络/超时
            r.error = f"{type(e).__name__}: {e}"
            r.elapsed_ms = round((time.perf_counter() - t0) * 1000, 1)
        return r

    def _read_stream(self, r: Resp, resp, t0: float):
        buf = bytearray()
        cur_event = None
        while True:
            line = resp.readline()
            if not line:
                break
            if r.ttfb_ms is None:
                r.ttfb_ms = round((time.perf_counter() - t0) * 1000, 1)
            buf.extend(line)
            if len(buf) > STREAM_CAP_BYTES:
                r.sse.append({"t_ms": round((time.perf_counter() - t0) * 1000, 1),
                              "event": None, "data": "<capture-cap-reached>"})
                break
            s = line.decode("utf-8", "replace").rstrip("\r\n")
            if not s:
                cur_event = None
                continue
            if s.startswith("event:"):
                cur_event = s[6:].strip()
            elif s.startswith("data:"):
                r.sse.append({"t_ms": round((time.perf_counter() - t0) * 1000, 1),
                              "event": cur_event, "data": s[5:].strip()[:20000]})
        r.raw = bytes(buf)


# ---------------------------------------------------------------- 数据构造

def long_prefix(n: int = 1080, tail: str = '以"结论："') -> str:
    pool = ("这份材料记录渠道接入验收的关键约束与判定口径，覆盖协议字段、流式终态、用量计量与缓存命中四个维度。"
            "验收要求逐条留存请求与响应原文，禁止以摘要替代证据，禁止跨用例复用结论。"
            "凡是两侧行为不一致之处，先排除传输层截断、再排除参数不被识别、最后才判定为厂商扩展缺失。")
    s = ""
    i = 0
    while len(s) < n:
        s += f"（{i + 1}）" + pool
        i += 1
    return s[:n] + tail


def strip_sse(r: Resp) -> list:
    """解析 SSE data 行 -> dict 列表（保留 event 名）。"""
    out = []
    for item in r.sse:
        d = item.get("data")
        if not d or d == "[DONE]" or d.startswith("<capture"):
            out.append({"event": item.get("event"), "data": d})
            continue
        try:
            out.append({"event": item.get("event"), "data": json.loads(d)})
        except Exception:
            out.append({"event": item.get("event"), "data": d})
    return out


def terminal_response(r: Resp):
    """从 responses 流式事件中取终态 response 对象。返回 (kind, payload)。

    先扫记录下来的事件（从尾部往前，终态总在末尾）；事件列表可能被截断，
    因此再兜底扫一遍完整原文 raw_text，保证大流（如 I4-A 上千事件）也能取到终态。
    """
    kinds = {"response.completed", "response.incomplete", "response.failed", "error"}
    for ev in reversed(strip_sse(r)):
        d = ev.get("data")
        if not isinstance(d, dict):
            continue
        typ = d.get("type") or ev.get("event")
        if typ in kinds:
            return typ, d
    # 兜底：直接从完整原文里找最后一个终态事件
    last = None
    for line in r.text.splitlines():
        line = line.strip()
        if not line.startswith("data:"):
            continue
        try:
            d = json.loads(line[5:].strip())
        except Exception:
            continue
        if isinstance(d, dict) and d.get("type") in kinds:
            last = (d.get("type"), d)
    return last if last else (None, None)


def usage_of(obj) -> dict:
    if not isinstance(obj, dict):
        return {}
    return obj.get("usage") or {}


def err_msg(r: Resp) -> str:
    b = r.json()
    if isinstance(b, dict):
        e = b.get("error")
        if isinstance(e, dict):
            return f"{e.get('type') or ''}/{e.get('code') or ''}: {str(e.get('message'))[:200]}"
        if isinstance(e, str):
            return e[:200]
    return r.text[:200].replace("\n", " ")


# ---------------------------------------------------------------- 判定工具

def res(verdict, reason, evidence=None, sig=None):
    return {"verdict": verdict, "reason": reason, "evidence": evidence or {}, "sig": sig or {}}


def net_error(r: Resp):
    if r.error:
        return res("ERROR", f"请求异常 {r.error}", {"label": r.label, "error": r.error},
                   {"transport": "error"})
    return None


def blocked(r: Resp):
    """429 / 余额不足 / 鉴权失败 -> BLOCKED（环境阻断，非协议判定）。"""
    if r.status in (401, 403):
        return res("BLOCKED", f"HTTP {r.status} 鉴权失败：{err_msg(r)}",
                   {"label": r.label, "status": r.status}, {"auth": r.status})
    if r.status == 429:
        return res("BLOCKED", f"HTTP 429 上游限流/欠费：{err_msg(r)}",
                   {"label": r.label, "status": r.status}, {"auth": 429})
    return None


# ---------------------------------------------------------------- 用例定义

def chat_body(model, messages, **kw):
    b = {"model": model, "messages": messages}
    b.update(kw)
    return b


def user_text(t):
    return {"role": "user", "content": t}


def resp_body(model, text, **kw):
    b = {"model": model, "input": [{"role": "user", "content": [{"type": "input_text", "text": text}]}]}
    b.update(kw)
    return b


# ---- I1 预填充续写（partial=true 长前缀）

def i1a_run(ctx, R, m):
    body = chat_body(m, [user_text("请把我给的开头续写完成，只输出续写内容，不要复述开头。"),
                         {"role": "assistant", "content": long_prefix(1080), "partial": True}],
                     max_tokens=256)
    return [R.call("I1-A", "POST", "/v1/chat/completions", body)]


def _content_nonempty(r):
    b = r.json() or {}
    ch = (b.get("choices") or [{}])[0]
    msg = ch.get("message") or {}
    content = msg.get("content") or ""
    if isinstance(content, list):
        content = "".join(x.get("text", "") for x in content if isinstance(x, dict))
    return content.strip(), ch.get("finish_reason"), msg


def i1a_judge(ctx, rs):
    r = rs[0]
    bad = net_error(r) or blocked(r)
    if bad:
        return bad
    if r.status != 200:
        return res("FAIL", f"HTTP {r.status}：{err_msg(r)}", {"status": r.status}, {"status": r.status})
    content, finish, msg = _content_nonempty(r)
    ev = {"status": 200, "content_len": len(content), "finish_reason": finish,
          "content_head": content[:120], "has_reasoning": bool(msg.get("reasoning_content")),
          "content_length_header": r.content_length, "received_bytes": r.received_bytes,
          "completion_tokens": ((r.json() or {}).get("usage") or {}).get("completion_tokens")}
    if content:
        return res("PASS", f"续写正文 {len(content)} 字（finish={finish}）", ev,
                   {"empty": False, "status": 200})
    return res("FAIL", "HTTP 200 但续写正文为空（长前缀 + partial=true 未产出正文）", ev,
               {"empty": True, "status": 200})


def i1b_run(ctx, R, m):
    body = chat_body(m, [user_text("请把我给的开头续写完成，只输出续写内容，不要复述开头。"),
                         {"role": "assistant", "content": long_prefix(1080), "partial": True}],
                     max_tokens=256, stream=True)
    return [R.call("I1-B", "POST", "/v1/chat/completions", body, stream=True)]


def i1b_judge(ctx, rs):
    r = rs[0]
    bad = net_error(r) or blocked(r)
    if bad:
        return bad
    if r.status != 200:
        return res("FAIL", f"HTTP {r.status}：{err_msg(r)}", {"status": r.status}, {"status": r.status})
    txt = "".join(str(ev["data"].get("choices", [{}])[0].get("delta", {}).get("content") or "")
                  for ev in strip_sse(r) if isinstance(ev.get("data"), dict))
    ev = {"status": 200, "delta_chars": len(txt), "head": txt[:120], "sse_events": len(r.sse)}
    if txt.strip():
        return res("PASS", f"流式同体请求续写出 {len(txt)} 字（非流式空/非空的对照臂）", ev,
                   {"empty": False, "status": 200})
    return res("FAIL", "流式同体请求也没有正文增量", ev, {"empty": True, "status": 200})


def i1c_run(ctx, R, m):
    short = "这家公司 2024 年营收同比增长 37%，主要来自"
    body = chat_body(m, [user_text("接着往下写一句话即可。"),
                         {"role": "assistant", "content": short, "partial": True}], max_tokens=64)
    return [R.call("I1-C", "POST", "/v1/chat/completions", body)]


def i1c_judge(ctx, rs):
    r = rs[0]
    bad = net_error(r) or blocked(r)
    if bad:
        return bad
    if r.status != 200:
        return res("FAIL", f"HTTP {r.status}：{err_msg(r)}", {"status": r.status}, {"status": r.status})
    content, finish, _ = _content_nonempty(r)
    ev = {"status": 200, "prefix_len": len("这家公司 2024 年营收同比增长 37%，主要来自"),
          "content_len": len(content), "content_head": content[:120], "finish_reason": finish}
    if content:
        return res("PASS", f"短前缀续写正常 {len(content)} 字（排除长度因素）", ev,
                   {"empty": False, "prefix_class": "short"})
    return res("FAIL", "短前缀 partial 续写同样为空（与长度无关）", ev, {"empty": True, "prefix_class": "short"})


def i1d_run(ctx, R, m):
    """对照臂：同长前缀但不带 partial（模型会当作历史 assistant 往复述）。"""
    body = chat_body(m, [user_text("请把我给的开头续写完成，只输出续写内容。"),
                         {"role": "assistant", "content": long_prefix(1080)}], max_tokens=256)
    return [R.call("I1-D", "POST", "/v1/chat/completions", body)]


def i1d_judge(ctx, rs):
    r = rs[0]
    bad = net_error(r) or blocked(r)
    if bad:
        return bad
    if r.status != 200:
        return res("OBSERVE", f"对照臂 HTTP {r.status}：{err_msg(r)}", {"status": r.status},
                   {"status": r.status})
    content, finish, _ = _content_nonempty(r)
    ev = {"status": 200, "content_len": len(content), "content_head": content[:120], "finish_reason": finish}
    if content:
        return res("OBSERVE", f"不带 partial 的同前缀请求有正文（{len(content)} 字）→ 空正文是 partial 通道特有",
                   ev, {"empty": False, "partial": False})
    return res("OBSERVE", "不带 partial 的同前缀请求也为空 → 疑为长输入正文抑制而非 partial 缺陷", ev,
               {"empty": True, "partial": False})


# ---- I2 非流式响应体截断

LONG_ASK = ("请输出一份约 1500 字的技术说明，分 10 个小节，每节不少于 120 字，"
            "小节标题用「1.」「2.」编号，内容必须具体，不要省略、不要用省略号跳过。")


def i2a_run(ctx, R, m):
    body = chat_body(m, [user_text(LONG_ASK)], max_tokens=8192)
    return [R.call("I2-A", "POST", "/v1/chat/completions", body)]


def _truncation_check(r) -> tuple[bool, dict]:
    """返回 (ok, evidence)。ok=True 表示未被截断。"""
    cl = r.content_length
    rec = r.received_bytes
    parse_ok = r.json() is not None
    ok = True
    if cl is not None and rec < cl:
        ok = False
    if not parse_ok:
        ok = False
    return ok, {"content_length_header": cl, "received_bytes": rec,
                "delta": (cl - rec) if cl is not None else None, "json_parse_ok": parse_ok,
                "tail": r.text[-160:] if r.raw else ""}


def i2a_judge(ctx, rs):
    r = rs[0]
    bad = net_error(r)
    if bad:
        return bad
    if r.status != 200:
        return blocked(r) or res("OBSERVE", f"HTTP {r.status}：{err_msg(r)}", {"status": r.status},
                                 {"status": r.status})
    ok, ev = _truncation_check(r)
    ev.update({"status": 200, "label": "I2-A",
               "reasoning_tokens": ((r.json() or {}).get("usage") or {}).get("completion_tokens_details", {})})
    sig = {"truncated": (not ok), "parse_ok": ev["json_parse_ok"]}
    if ok:
        return res("PASS", f"chat 非流式大响应完整（{ev['received_bytes']}B，CL={ev['content_length_header']}）", ev, sig)
    why = []
    if ev["content_length_header"] is not None and ev["received_bytes"] < ev["content_length_header"]:
        why.append(f"实收 {ev['received_bytes']}B < 声明 {ev['content_length_header']}B（差 {ev['delta']}B）")
    if not ev["json_parse_ok"]:
        why.append("JSON 解析失败")
    return res("FAIL", "chat 非流式响应体被截断：" + "；".join(why), ev, sig)


def i2b_run(ctx, R, m):
    body = resp_body(m, LONG_ASK, max_output_tokens=8192, reasoning={"effort": "max"}, store=False)
    return [R.call("I2-B", "POST", "/v1/responses", body)]


def i2b_judge(ctx, rs):
    r = rs[0]
    bad = net_error(r)
    if bad:
        return bad
    if r.status != 200:
        return blocked(r) or res("OBSERVE", f"HTTP {r.status}：{err_msg(r)}", {"status": r.status},
                                 {"status": r.status})
    ok, ev = _truncation_check(r)
    b = r.json() or {}
    ev.update({"status": 200, "label": "I2-B", "out_status": b.get("status"),
               "usage": b.get("usage")})
    sig = {"truncated": (not ok), "parse_ok": ev["json_parse_ok"]}
    if ok:
        return res("PASS", f"responses 非流式 effort=max 完整（{ev['received_bytes']}B）", ev, sig)
    why = []
    if ev["content_length_header"] is not None and ev["received_bytes"] < ev["content_length_header"]:
        why.append(f"实收 {ev['received_bytes']}B < 声明 {ev['content_length_header']}B")
    if not ev["json_parse_ok"]:
        why.append("JSON 解析失败")
    return res("FAIL", "responses 非流式响应体被截断：" + "；".join(why), ev, sig)


def i2c_run(ctx, R, m):
    body = chat_body(m, [user_text(LONG_ASK)], max_tokens=2048)
    return [R.call("I2-C", "POST", "/v1/chat/completions", body)]


def i2c_judge(ctx, rs):
    r = rs[0]
    bad = net_error(r)
    if bad:
        return bad
    if r.status != 200:
        return blocked(r) or res("OBSERVE", f"HTTP {r.status}：{err_msg(r)}", {"status": r.status},
                                 {"status": r.status})
    ok, ev = _truncation_check(r)
    ev.update({"status": 200, "label": "I2-C", "budget": 2048})
    sig = {"truncated": (not ok), "parse_ok": ev["json_parse_ok"]}
    if ok:
        return res("PASS", f"2048 预算档响应完整（{ev['received_bytes']}B）", ev, sig)
    return res("FAIL", f"2048 预算档同样截断（实收 {ev['received_bytes']}B）", ev, sig)


# ---- I3 completed_at 与 status=incomplete

def i3a_run(ctx, R, m):
    body = resp_body(m, LONG_ASK, max_output_tokens=64, stream=True)
    return [R.call("I3-A", "POST", "/v1/responses", body, stream=True)]


def _judge_terminal(ctx, rs, label, want_stream=True):
    r = rs[0]
    bad = net_error(r) or blocked(r)
    if bad:
        return bad
    if r.status != 200:
        return res("FAIL", f"HTTP {r.status}：{err_msg(r)}", {"status": r.status}, {"status": r.status})
    if want_stream:
        kind, payload = terminal_response(r)
        if not kind:
            return res("FAIL", "流式无终态事件", {"label": label, "sse_events": len(r.sse)},
                       {"terminal": None})
        resp = payload.get("response") or payload
    else:
        resp = r.json() or {}
        kind = "response." + str(resp.get("status") or "?")
    status = resp.get("status")
    completed_at = resp.get("completed_at")
    inc = (resp.get("incomplete_details") or {})
    ev = {"label": label, "terminal": kind, "status": status, "completed_at": completed_at,
          "created_at": resp.get("created_at"), "incomplete_reason": inc.get("reason"),
          "usage": resp.get("usage")}
    sig = {"status": status, "completed_at_null": completed_at is None}
    if status != "incomplete":
        return res("OBSERVE", f"未进入 incomplete（status={status}）→ 本臂未触发目标状态", ev, sig)
    if completed_at is None:
        return res("PASS", "status=incomplete 且 completed_at 为 null", ev, sig)
    return res("FAIL", f"status=incomplete 但 completed_at={completed_at}（应为 null）", ev, sig)


def i3a_judge(ctx, rs):
    return _judge_terminal(ctx, rs, "I3-A", want_stream=True)


def i3b_run(ctx, R, m):
    body = resp_body(m, LONG_ASK, max_output_tokens=64)
    return [R.call("I3-B", "POST", "/v1/responses", body)]


def i3b_judge(ctx, rs):
    return _judge_terminal(ctx, rs, "I3-B", want_stream=False)


def i3c_run(ctx, R, m):
    body = resp_body(m, LONG_ASK, max_output_tokens=64, stream=True, reasoning={"effort": "low"})
    return [R.call("I3-C", "POST", "/v1/responses", body, stream=True)]


def i3c_judge(ctx, rs):
    r = rs[0]
    if r.status == 400:
        return res("OBSERVE", f"effort=low 不被接受：{err_msg(r)}", {"status": 400}, {"status": 400})
    return _judge_terminal(ctx, rs, "I3-C", want_stream=True)


# ---- I4 usage 一致性

COMPLEX = ("先列出三条互相冲突的验收标准，再逐条评估其可执行性并给出仲裁结论，最后给出一段三百字的复盘。")


def i4a_run(ctx, R, m):
    body = resp_body(m, COMPLEX, max_output_tokens=16384, stream=True,
                     reasoning={"effort": "max", "context": "all_turns"})
    return [R.call("I4-A", "POST", "/v1/responses", body, stream=True)]


def _usage_judge(ctx, rs, label, want_stream=True):
    r = rs[0]
    bad = net_error(r) or blocked(r)
    if bad:
        return bad
    if r.status != 200:
        return res("OBSERVE", f"HTTP {r.status}：{err_msg(r)}", {"status": r.status}, {"status": r.status})
    if want_stream:
        kind, payload = terminal_response(r)
        if not kind:
            return res("FAIL", "流式无终态事件，无法取 usage", {"label": label}, {"terminal": None})
        resp = payload.get("response") or payload
    else:
        resp = r.json() or {}
        kind = "response." + str(resp.get("status") or "?")
    u = usage_of(resp)
    out = u.get("output_tokens")
    det = u.get("output_tokens_details") or {}
    rt = det.get("reasoning_tokens")
    inp = u.get("input_tokens")
    tot = u.get("total_tokens")
    ev = {"label": label, "terminal": kind, "usage": u, "output_tokens": out,
          "reasoning_tokens": rt, "input_tokens": inp, "total_tokens": tot}
    if out is None or rt is None:
        return res("OBSERVE", "usage 缺 output_tokens / reasoning_tokens 明细", ev, {"usage": "missing"})
    sig = {"reasoning_gt_output": (rt > out), "sum_ok": (inp is not None and tot is not None and (inp + out) == tot)}
    if rt > out:
        return res("FAIL", f"reasoning_tokens={rt} > output_tokens={out}（用量自相矛盾）", ev, sig)
    if inp is not None and tot is not None and (inp + out) != tot:
        return res("FAIL", f"input({inp})+output({out})≠total({tot})", ev, sig)
    return res("PASS", f"usage 自洽：reasoning={rt} ≤ output={out}，total={tot}", ev, sig)


def i4a_judge(ctx, rs):
    return _usage_judge(ctx, rs, "I4-A", True)


def i4b_run(ctx, R, m):
    body = resp_body(m, COMPLEX, max_output_tokens=16384,
                     reasoning={"effort": "max", "context": "all_turns"})
    return [R.call("I4-B", "POST", "/v1/responses", body)]


def i4b_judge(ctx, rs):
    return _usage_judge(ctx, rs, "I4-B", False)


# ---- I5 encrypted_content

def i5a_run(ctx, R, m):
    body = resp_body(m, "用两句话解释什么是首字延迟。", include=["reasoning.encrypted_content"], store=True)
    return [R.call("I5-A", "POST", "/v1/responses", body)]


def _enc_judge(rs, label):
    r = rs[0]
    bad = net_error(r) or blocked(r)
    if bad:
        return bad
    if r.status != 200:
        return res("OBSERVE", f"HTTP {r.status}：{err_msg(r)}", {"status": r.status}, {"status": r.status})
    b = r.json() or {}
    items = b.get("output") or []
    reasoning = [it for it in items if isinstance(it, dict) and it.get("type") == "reasoning"]
    enc = [it for it in reasoning if isinstance(it.get("encrypted_content"), str) and it["encrypted_content"]]
    ev = {"label": label, "status": 200, "reasoning_items": len(reasoning),
          "with_encrypted": len(enc), "ids": b.get("id"),
          "output_types": [it.get("type") for it in items if isinstance(it, dict)],
          "requested_include": ["reasoning.encrypted_content"]}
    if not reasoning:
        return res("OBSERVE", "响应里没有 reasoning 项，无从校验 encrypted_content", ev, {"reasoning": 0})
    if enc:
        return res("PASS", f"{len(enc)}/{len(reasoning)} 个 reasoning 项带 encrypted_content", ev,
                   {"has_enc": True})
    return res("FAIL", "显式 include=reasoning.encrypted_content 但 reasoning 项均无 encrypted_content", ev,
               {"has_enc": False})


def i5a_judge(ctx, rs):
    b = (rs[0].json() or {})
    ctx["resp_id"] = b.get("id")
    return _enc_judge(rs, "I5-A")


def i5b_run(ctx, R, m):
    body = resp_body(m, "用两句话解释什么是首字延迟。", include=["reasoning.encrypted_content"],
                     store=True, stream=True)
    return [R.call("I5-B", "POST", "/v1/responses", body, stream=True)]


def i5b_judge(ctx, rs):
    r = rs[0]
    bad = net_error(r) or blocked(r)
    if bad:
        return bad
    if r.status != 200:
        return res("OBSERVE", f"HTTP {r.status}：{err_msg(r)}", {"status": r.status}, {"status": r.status})
    kind, payload = terminal_response(r)
    resp = (payload or {}).get("response") or payload or {}
    items = resp.get("output") or []
    reasoning = [it for it in items if isinstance(it, dict) and it.get("type") == "reasoning"]
    enc = [it for it in reasoning if it.get("encrypted_content")]
    ev = {"label": "I5-B", "terminal": kind, "reasoning_items": len(reasoning), "with_encrypted": len(enc)}
    if not reasoning:
        return res("OBSERVE", "流式终态无量 reasoning 项", ev, {"reasoning": 0})
    if enc:
        return res("PASS", f"流式 {len(enc)}/{len(reasoning)} 个 reasoning 项带 encrypted_content", ev,
                   {"has_enc": True})
    return res("FAIL", "流式终态 reasoning 项无 encrypted_content", ev, {"has_enc": False})


def i5c_run(ctx, R, m):
    prev = ctx.get("resp_id")
    if not prev:
        return []
    body = {"model": m, "input": "接着上面继续，补一句结论。", "previous_response_id": prev,
            "include": ["reasoning.encrypted_content"], "store": True}
    return [R.call("I5-C", "POST", "/v1/responses", body)]


def i5c_judge(ctx, rs):
    if not rs:
        return res("OBSERVE", "I5-A 未产出 response id，续接无法构造", {}, {"chain": "skipped"})
    r = rs[0]
    bad = net_error(r) or blocked(r)
    if bad:
        return bad
    if r.status != 200:
        return res("FAIL", f"续接 HTTP {r.status}：{err_msg(r)}", {"status": r.status},
                   {"status": r.status})
    b = r.json() or {}
    txt = ""
    for it in b.get("output") or []:
        for c in it.get("content") or []:
            if isinstance(c, dict) and c.get("type") in ("output_text", "text"):
                txt += c.get("text") or ""
    ev = {"label": "I5-C", "status": 200, "out_status": b.get("status"), "text_len": len(txt),
          "text_head": txt[:120]}
    if txt.strip():
        return res("PASS", f"previous_response_id 续接成功（{len(txt)} 字）", ev, {"chain": "ok"})
    return res("FAIL", "续接 200 但无正文", ev, {"chain": "empty"})


# ---- I6 tool_choice

TOOLS = [{
    "type": "function",
    "name": "get_weather",
    "description": "查询指定城市当前天气",
    "parameters": {"type": "object",
                   "properties": {"city": {"type": "string", "description": "城市名"}},
                   "required": ["city"]},
}]


def i6a_run(ctx, R, m):
    body = resp_body(m, "杭州现在天气如何？", tools=TOOLS, tool_choice="required")
    return [R.call("I6-A", "POST", "/v1/responses", body)]


def i6a_judge(ctx, rs):
    r = rs[0]
    bad = net_error(r) or blocked(r)
    if bad:
        return bad
    b = r.json() or {}
    calls = [it for it in (b.get("output") or []) if isinstance(it, dict) and it.get("type") == "function_call"]
    ev = {"label": "I6-A", "status": r.status, "error": err_msg(r) if r.status != 200 else None,
          "function_calls": len(calls), "tool_choice": "required"}
    if r.status == 200 and calls:
        return res("PASS", f"tool_choice=required 被接受并产出 {len(calls)} 个 function_call", ev,
                   {"status": 200, "calls": True})
    if r.status == 400:
        return res("OBSERVE", f"tool_choice=required 被拒绝（HTTP 400）：{err_msg(r)} → 与原厂同构，无对照价值",
                   ev, {"status": 400, "calls": False})
    return res("FAIL", f"HTTP {r.status}：{err_msg(r)}", ev, {"status": r.status, "calls": False})


def i6b_run(ctx, R, m):
    body = resp_body(m, "杭州现在天气如何？", tools=TOOLS,
                     tool_choice={"type": "function", "name": "get_weather"})
    return [R.call("I6-B", "POST", "/v1/responses", body)]


def i6b_judge(ctx, rs):
    r = rs[0]
    bad = net_error(r) or blocked(r)
    if bad:
        return bad
    b = r.json() or {}
    calls = [it for it in (b.get("output") or []) if isinstance(it, dict) and it.get("type") == "function_call"]
    if calls:
        ctx["call_id"] = calls[0].get("call_id") or calls[0].get("id")
        ctx["call_args"] = calls[0].get("arguments")
        ctx["resp_id_b"] = b.get("id")
    ev = {"label": "I6-B", "status": r.status, "function_calls": len(calls),
          "call_name": calls[0].get("name") if calls else None,
          "arguments": calls[0].get("arguments") if calls else None}
    if r.status == 200 and calls:
        return res("PASS", f"指名 function 选择生效（{calls[0].get('name')}）", ev,
                   {"status": 200, "calls": True})
    if r.status == 400:
        return res("FAIL", f"指名 tool_choice 也 400：{err_msg(r)}", ev, {"status": 400, "calls": False})
    return res("FAIL", f"HTTP {r.status} 未产出 function_call", ev, {"status": r.status, "calls": False})


def i6c_run(ctx, R, m):
    call_id = ctx.get("call_id")
    if not call_id:
        return []
    body = {"model": m, "input": [{"type": "function_call_output", "call_id": call_id,
                                   "output": json.dumps({"temp_c": 24, "sky": "多云"}, ensure_ascii=False)}],
            "tools": TOOLS, "tool_choice": {"type": "function", "name": "get_weather"}}
    if ctx.get("resp_id_b"):
        body["previous_response_id"] = ctx["resp_id_b"]
    return [R.call("I6-C", "POST", "/v1/responses", body)]


def i6c_judge(ctx, rs):
    if not rs:
        return res("OBSERVE", "I6-B 未产出 call_id，工具回传无法构造", {}, {"chain": "skipped"})
    r = rs[0]
    bad = net_error(r) or blocked(r)
    if bad:
        return bad
    b = r.json() or {}
    txt = ""
    calls = []
    for it in b.get("output") or []:
        if not isinstance(it, dict):
            continue
        if it.get("type") == "function_call":
            calls.append(it.get("name"))
        for c in it.get("content") or []:
            if isinstance(c, dict) and c.get("type") in ("output_text", "text"):
                txt += c.get("text") or ""
    ev = {"label": "I6-C", "status": r.status, "text_len": len(txt), "text_head": txt[:160],
          "repeat_calls": calls, "error": err_msg(r) if r.status != 200 else None}
    if r.status != 200:
        return res("FAIL", f"工具回传 HTTP {r.status}：{err_msg(r)}", ev, {"status": r.status})
    if txt.strip():
        return res("PASS", f"工具回传轮产出自然语言（{len(txt)} 字）", ev, {"status": 200, "text": True})
    return res("FAIL", "工具回传轮 200 但无自然语言收尾", ev, {"status": 200, "text": False})


# ---- I7 prompt_cache_key

CACHE_PREFIX = long_prefix(6000, tail="以上是公共前缀，下面问：这段材料一共提到几个维度？")


def i7a_run(ctx, R, m):
    key = "probe-cache-" + uuid.uuid4().hex[:8]
    ctx["cache_key"] = key
    body = resp_body(m, CACHE_PREFIX, prompt_cache_key=key, max_output_tokens=128)
    return [R.call("I7-A", "POST", "/v1/responses", body)]


def _cache_judge(rs, label, expect_hit):
    r = rs[0]
    bad = net_error(r) or blocked(r)
    if bad:
        return bad
    if r.status != 200:
        return res("OBSERVE", f"HTTP {r.status}：{err_msg(r)}", {"status": r.status}, {"status": r.status})
    b = r.json() or {}
    u = usage_of(b)
    det = u.get("input_tokens_details") or {}
    cached = det.get("cached_tokens")
    ev = {"label": label, "status": 200, "usage": u, "cached_tokens": cached,
          "prompt_cache_key": b.get("prompt_cache_key") or (r.req_body or {}).get("prompt_cache_key")}
    sig = {"cached_bucket": ("none" if cached is None else ("zero" if cached == 0 else "hit"))}
    if cached is None:
        return res("OBSERVE", "usage 未给出 input_tokens_details.cached_tokens", ev, sig)
    if expect_hit:
        if cached > 0:
            return res("PASS", f"同 prompt_cache_key 重复请求命中缓存（cached_tokens={cached}）", ev, sig)
        return res("FAIL", "同 prompt_cache_key 重复请求 cached_tokens=0，未命中", ev, sig)
    if cached > 0:
        return res("OBSERVE", f"换 key 仍命中（cached_tokens={cached}）→ 命中来自前缀隐式缓存", ev, sig)
    return res("PASS", f"换 key 未命中（cached_tokens={cached}），与 prompt_cache_key 语义一致", ev, sig)


def i7a_judge(ctx, rs):
    return _cache_judge(rs, "I7-A(冷)", expect_hit=False)


def i7b_run(ctx, R, m):
    body = resp_body(m, CACHE_PREFIX, prompt_cache_key=ctx.get("cache_key", "probe-cache-fixed"),
                     max_output_tokens=128)
    return [R.call("I7-B", "POST", "/v1/responses", body)]


def i7b_judge(ctx, rs):
    return _cache_judge(rs, "I7-B(热/同 key)", expect_hit=True)


def i7c_run(ctx, R, m):
    body = resp_body(m, CACHE_PREFIX, prompt_cache_key="probe-cache-other-" + uuid.uuid4().hex[:8],
                     max_output_tokens=128)
    return [R.call("I7-C", "POST", "/v1/responses", body)]


def i7c_judge(ctx, rs):
    return _cache_judge(rs, "I7-C(异 key)", expect_hit=False)


# ---- I8 conversations

def i8a_run(ctx, R, m):
    body = {"metadata": {"probe": "kimi-8items", "item": "I8"}}
    return [R.call("I8-A", "POST", "/v1/conversations", body)]


def i8a_judge(ctx, rs):
    r = rs[0]
    bad = net_error(r) or blocked(r)
    if bad:
        return bad
    b = r.json() or {}
    cid = b.get("id")
    if cid:
        ctx["conv_id"] = cid
    ev = {"label": "I8-A", "status": r.status, "id": cid, "error": err_msg(r) if r.status != 200 else None}
    if r.status == 200 and cid:
        return res("PASS", f"Conversation 创建成功 id={cid}", ev, {"status": 200, "created": True})
    if r.status == 404:
        return res("OBSERVE", "POST /v1/conversations 返回 404（两侧同构 → 多轮会话链无对照价值）", ev,
                   {"status": 404, "created": False})
    return res("FAIL", f"创建失败 HTTP {r.status}：{err_msg(r)}", ev, {"status": r.status, "created": False})


def i8b_run(ctx, R, m):
    if not ctx.get("conv_id"):
        return []
    body = {"model": m, "conversation": ctx["conv_id"], "input": "记住：暗号是蓝月亮。只回一个字：好。",
            "store": True}
    return [R.call("I8-B", "POST", "/v1/responses", body)]


def _resp_text(b) -> str:
    txt = ""
    for it in (b or {}).get("output") or []:
        if not isinstance(it, dict):
            continue
        for c in it.get("content") or []:
            if isinstance(c, dict) and c.get("type") in ("output_text", "text"):
                txt += c.get("text") or ""
    return txt


def i8b_judge(ctx, rs):
    if not rs:
        return res("OBSERVE", "Conversation 未创建，续接步骤跳过", {}, {"chain": "skipped"})
    r = rs[0]
    bad = net_error(r) or blocked(r)
    if bad:
        return bad
    b = r.json() or {}
    txt = _resp_text(b)
    ctx["resp_id_8"] = b.get("id")
    ev = {"label": "I8-B", "status": r.status, "text_head": txt[:100],
          "error": err_msg(r) if r.status != 200 else None}
    if r.status == 200:
        return res("PASS" if txt.strip() else "OBSERVE",
                   f"会话内首轮 200（正文 {len(txt)} 字）", ev, {"status": 200, "text": bool(txt.strip())})
    return res("FAIL", f"会话内首轮 HTTP {r.status}：{err_msg(r)}", ev, {"status": r.status, "text": False})


def i8c_run(ctx, R, m):
    if not ctx.get("conv_id"):
        return []
    body = {"model": m, "conversation": ctx["conv_id"], "input": "我刚才让你记住的暗号是什么？只回暗号。",
            "store": True}
    return [R.call("I8-C", "POST", "/v1/responses", body)]


def i8c_judge(ctx, rs):
    if not rs:
        return res("OBSERVE", "Conversation 未创建，第二轮跳过", {}, {"chain": "skipped"})
    r = rs[0]
    bad = net_error(r) or blocked(r)
    if bad:
        return bad
    b = r.json() or {}
    txt = _resp_text(b)
    hit = "蓝月亮" in txt
    ev = {"label": "I8-C", "status": r.status, "text_head": txt[:160], "memory_hit": hit,
          "error": err_msg(r) if r.status != 200 else None}
    if r.status != 200:
        return res("FAIL", f"会话第二轮 HTTP {r.status}：{err_msg(r)}", ev, {"status": r.status, "memory": False})
    if hit:
        return res("PASS", "会话记忆跨轮生效（命中「蓝月亮」）", ev, {"status": 200, "memory": True})
    return res("FAIL", "会话第二轮未召回暗号（跨轮记忆未生效）", ev, {"status": 200, "memory": False})


# ---------------------------------------------------------------- 用例表

CASES = [
    dict(id="I1-A", item=1, desc="chat 非流式：1100 字前缀 + partial=true，期望续写正文非空", run=i1a_run, judge=i1a_judge),
    dict(id="I1-B", item=1, desc="chat 流式：同体对照臂（流式应出增量）", run=i1b_run, judge=i1b_judge),
    dict(id="I1-C", item=1, desc="chat 非流式：短前缀 + partial=true（排除长度因素）", run=i1c_run, judge=i1c_judge),
    dict(id="I1-D", item=1, desc="chat 非流式：长前缀但不带 partial（对照臂）", run=i1d_run, judge=i1d_judge),

    dict(id="I2-A", item=2, desc="chat 非流式 8192 预算大响应：实收字节 vs Content-Length + JSON 可解析", run=i2a_run, judge=i2a_judge),
    dict(id="I2-B", item=2, desc="responses 非流式 effort=max 8192 预算：同上校验", run=i2b_run, judge=i2b_judge),
    dict(id="I2-C", item=2, desc="chat 非流式 2048 预算：中小响应是否也截断", run=i2c_run, judge=i2c_judge),

    dict(id="I3-A", item=3, desc="responses 流式 max_output_tokens=64：终态 incomplete 时 completed_at 必须 null", run=i3a_run, judge=i3a_judge),
    dict(id="I3-B", item=3, desc="responses 非流式 max_output_tokens=64：同上", run=i3b_run, judge=i3b_judge),
    dict(id="I3-C", item=3, desc="responses 流式 effort=low + 64 预算：低思考档同上", run=i3c_run, judge=i3c_judge),

    dict(id="I4-A", item=4, desc="responses 流式 effort=max/all_turns 16384：reasoning_tokens ≤ output_tokens 且 input+output=total", run=i4a_run, judge=i4a_judge),
    dict(id="I4-B", item=4, desc="responses 非流式同参：usage 一致性", run=i4b_run, judge=i4b_judge),

    dict(id="I5-A", item=5, desc="responses 非流式 include=reasoning.encrypted_content：reasoning 项须带密文", run=i5a_run, judge=i5a_judge),
    dict(id="I5-B", item=5, desc="responses 流式同参：终态 reasoning 项须带密文", run=i5b_run, judge=i5b_judge),
    dict(id="I5-C", item=5, desc="previous_response_id 续接一轮（密文可用性）", run=i5c_run, judge=i5c_judge),

    dict(id="I6-A", item=6, desc="tool_choice=required：两侧是否 400（契约 vs 缺陷）", run=i6a_run, judge=i6a_judge),
    dict(id="I6-B", item=6, desc="tool_choice=指名 function：应产出 function_call", run=i6b_run, judge=i6b_judge),
    dict(id="I6-C", item=6, desc="function_call_output 回传轮：应产出自然语言收尾", run=i6c_run, judge=i6c_judge),

    dict(id="I7-A", item=7, desc="responses 6000 字公共前缀 + 新 prompt_cache_key（冷）", run=i7a_run, judge=i7a_judge),
    dict(id="I7-B", item=7, desc="同 body 同 key 重发（热）：cached_tokens 应 >0", run=i7b_run, judge=i7b_judge),
    dict(id="I7-C", item=7, desc="同前缀换 key：不应命中", run=i7c_run, judge=i7c_judge),

    dict(id="I8-A", item=8, desc="POST /v1/conversations 创建", run=i8a_run, judge=i8a_judge),
    dict(id="I8-B", item=8, desc="conversation=id 首轮对话", run=i8b_run, judge=i8b_judge),
    dict(id="I8-C", item=8, desc="同会话第二轮：应召回上轮暗号", run=i8c_run, judge=i8c_judge),
]

ITEM_TITLES = {
    1: "预填充续写 partial=true 长前缀（chat 非流式）",
    2: "非流式响应体传输截断（字节数/JSON 可解析）",
    3: "status=incomplete 时 completed_at 应为 null",
    4: "usage 一致性（reasoning_tokens ≤ output_tokens）",
    5: "include=reasoning.encrypted_content 密文回传",
    6: "tool_choice=required / 指名选择 / 回传轮",
    7: "prompt_cache_key 重复请求缓存命中",
    8: "/v1/conversations 创建与会话续接",
}


# ---------------------------------------------------------------- 轮次执行

def run_round(target: dict, round_no: int, only, timeout: float, offline: bool, raw_sink) -> dict:
    R = Recorder(target["base_url"], target["key"], timeout, offline=offline)
    ctx = {}
    results = []
    for case in CASES:
        if only and case["item"] not in only:
            continue
        ctx["_round"] = round_no
        start = len(R.resps)
        try:
            case["run"](ctx, R, target["model"])
        except Exception as e:
            results.append({"id": case["id"], "item": case["item"], "desc": case["desc"],
                            "verdict": "ERROR", "reason": f"用例执行异常 {type(e).__name__}: {e}",
                            "evidence": {"traceback": traceback.format_exc()[-1200:]}, "sig": {"run": "error"}})
            continue
        resps = R.resps[start:]
        try:
            out = case["judge"](ctx, resps)
        except Exception as e:
            out = {"verdict": "ERROR", "reason": f"判定异常 {type(e).__name__}: {e}",
                   "evidence": {"traceback": traceback.format_exc()[-1200:]}, "sig": {"judge": "error"}}
        out.update({"id": case["id"], "item": case["item"], "desc": case["desc"],
                    "request_labels": [x.label for x in resps]})
        results.append(out)
        if raw_sink is not None:
            for rr in resps:
                raw_sink.write(json.dumps(rr.to_record(full_raw=True), ensure_ascii=False) + "\n")
            raw_sink.flush()
    return {"round": round_no, "results": results, "requests": len(R.resps),
            "resps": R.resps}


def merge_rounds(rounds: list) -> dict:
    by_id = {}
    order = []
    for rd in rounds:
        for r in rd["results"]:
            if r["id"] not in by_id:
                by_id[r["id"]] = {"id": r["id"], "item": r["item"], "desc": r["desc"], "rounds": []}
                order.append(r["id"])
            by_id[r["id"]]["rounds"].append({"round": rd["round"], "verdict": r["verdict"],
                                             "reason": r.get("reason", ""),
                                             "evidence": r.get("evidence") or {},
                                             "sig": r.get("sig") or {}})
    merged = []
    for cid in order:
        c = by_id[cid]
        sigs = [json.dumps(x["sig"], ensure_ascii=False, sort_keys=True) for x in c["rounds"]]
        stable = len(set(sigs)) == 1
        verd = [x["verdict"] for x in c["rounds"]]
        if not stable:
            verdict = "UNSTABLE"
        elif "FAIL" in verd:
            verdict = "FAIL"
        elif "BLOCKED" in verd:
            verdict = "BLOCKED"
        elif "ERROR" in verd:
            verdict = "ERROR"
        elif "OBSERVE" in verd:
            verdict = "OBSERVE"
        else:
            verdict = "PASS"
        c["stable"] = stable
        c["verdict"] = verdict
        c["round_verdicts"] = verd
        merged.append(c)
    return merged


def summarize_items(cases: list) -> list:
    items = {}
    for c in cases:
        items.setdefault(c["item"], []).append(c)
    out = []
    for item in sorted(items):
        cs = items[item]
        counts = {}
        for c in cs:
            counts[c["verdict"]] = counts.get(c["verdict"], 0) + 1
        if counts.get("FAIL"):
            verdict = "FAIL"
        elif counts.get("UNSTABLE"):
            verdict = "UNSTABLE"
        elif counts.get("BLOCKED") and len(counts) == 1:
            verdict = "BLOCKED"
        elif counts.get("OBSERVE"):
            verdict = "OBSERVE"
        else:
            verdict = "PASS"
        out.append({"item": item, "title": ITEM_TITLES.get(item, ""), "verdict": verdict,
                    "counts": counts, "cases": [c["id"] for c in cs]})
    return out


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="kimi-k3.1-pro 8 项测试项探针（双轮去不稳定，原样留存）")
    ap.add_argument("--target", default="official", help="official | 渠道号(如 737) | 自定义别名")
    ap.add_argument("--site", default="global", help="渠道站点：cn|global|video")
    ap.add_argument("--channel", default=None, help="渠道号（默认取 --target）")
    ap.add_argument("--model", default=DEFAULT_MODEL)
    ap.add_argument("--base-url", default=None)
    ap.add_argument("--key-file", default=None, help="官方 Key 文件，默认 .secrets/moonshot_official.env")
    ap.add_argument("--rounds", type=int, default=2)
    ap.add_argument("--only", default=None, help="只跑指定项，如 I1,I3")
    ap.add_argument("--timeout", type=float, default=600.0)
    ap.add_argument("--out", default=None, help="报告 JSON 路径")
    ap.add_argument("--dry-run", action="store_true", help="离线打印将发出的请求体，不联网")
    ap.add_argument("--self-test", action="store_true", help="离线自检（不联网）")
    ap.add_argument("--compare", nargs=2, default=None, metavar=("A", "B"), help="比对两份报告 JSON")
    args = ap.parse_args(argv)

    if args.self_test:
        return self_test()
    if args.compare:
        return compare_reports(args.compare[0], args.compare[1])

    only = None
    if args.only:
        only = {int(x.strip().lstrip("Ii")) for x in args.only.split(",") if x.strip()}

    target = resolve_target(args)
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    out_path = Path(args.out) if args.out else OUT_DIR / f"{target['target']}_{stamp}.json"
    raw_path = out_path.with_name(out_path.stem + "_raw.jsonl")

    print(f"[target] {target['target']}  base={target['base_url']}  model={target['model']}  "
          f"key={mask_key(target['key'])}", flush=True)
    print(f"[plan] rounds={args.rounds} cases={len([c for c in CASES if not only or c['item'] in only])} "
          f"offline={args.dry_run}", flush=True)

    rounds = []
    with raw_path.open("w", encoding="utf-8") as sink:
        for n in range(1, args.rounds + 1):
            print(f"[round {n}] start", flush=True)
            rd = run_round(target, n, only, args.timeout, args.dry_run, None if args.dry_run else sink)
            for r in rd["results"]:
                print(f"  {r['id']:<6} {r['verdict']:<8} {r['reason'][:110]}", flush=True)
            print(f"[round {n}] done requests={rd['requests']}", flush=True)
            rounds.append(rd)
            if args.dry_run:
                break

        if args.dry_run:
            def _brief(o, depth=0):
                if isinstance(o, str):
                    return o if len(o) <= 240 else o[:160] + f"…<+{len(o) - 160}字>"
                if isinstance(o, dict):
                    return {k: _brief(v, depth + 1) for k, v in o.items()}
                if isinstance(o, list):
                    return [_brief(v, depth + 1) for v in o]
                return o
            for rd in rounds:
                for rr in rd["resps"]:
                    print(f"\n=== {rr.label} {rr.method} {rr.url} ===")
                    print(json.dumps(_brief(rr.req_body), ensure_ascii=False, indent=2))
            return 0

    merged = merge_rounds(rounds)
    items = summarize_items(merged)
    report = {
        "schema": "kimi-8items/v1",
        "target": target["target"],
        "base_url": target["base_url"],
        "site": target["site"],
        "channel": target["channel"],
        "model": target["model"],
        "key_masked": mask_key(target["key"]),
        "key_source": target["key_source"],
        "rounds": args.rounds,
        "started_at": now_iso(),
        "requests_total": sum(rd["requests"] for rd in rounds),
        "raw_jsonl": str(raw_path.relative_to(ROOT) if str(raw_path).startswith(str(ROOT)) else raw_path),
        "cases": merged,
        "items": items,
        "unstable": [c["id"] for c in merged if not c["stable"]],
        "summary": {v: sum(1 for c in merged if c["verdict"] == v) for v in VERDICTS + ("UNSTABLE",)},
    }
    out_path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print("\n[item verdicts]")
    for it in items:
        print(f"  I{it['item']}  {it['verdict']:<8} {it['title']}  {it['counts']}")
    print(f"\n[unstable] {report['unstable'] or '无'}")
    print(f"[report] {out_path}")
    print(f"[raw   ] {raw_path}  ({report['requests_total']} 次请求原文)")
    return 0


# ---------------------------------------------------------------- 自检 / 比对

def _fake(label, status, body_text, headers=None, req_body=None):
    r = Resp(label, "POST", "http://offline.local/x", {}, req_body or {})
    r.status = status
    r.headers = headers or {"content-type": "application/json"}
    r.raw = body_text.encode("utf-8")
    return r


def self_test() -> int:
    fails = []
    ids = [c["id"] for c in CASES]
    if len(ids) != len(set(ids)):
        fails.append("用例 id 重复")
    if sorted({c["item"] for c in CASES}) != list(range(1, 9)):
        fails.append("测试项未覆盖 1..8")
    for c in CASES:
        if not callable(c["run"]) or not callable(c["judge"]):
            fails.append(f"{c['id']} 缺 run/judge")

    # 关键判定逻辑回归
    if len(long_prefix(1080)) != 1080 + len('以"结论："'):
        fails.append(f"long_prefix 长度异常 {len(long_prefix(1080))}")
    if not long_prefix(1080).endswith('以"结论："'):
        fails.append("long_prefix 未以 结论： 收束")
    if len(long_prefix(6000, tail="以上是")) < 6000:
        fails.append("long_prefix 自定义 tail 长度异常")

    # I1-A: 空正文应 FAIL
    r = _fake("I1-A", 200, json.dumps({"choices": [{"message": {"content": ""}, "finish_reason": "length"}],
                                       "usage": {"completion_tokens": 13}}))
    if i1a_judge({}, [r])["verdict"] != "FAIL":
        fails.append("I1-A 空正文未判 FAIL")
    r = _fake("I1-A", 200, json.dumps({"choices": [{"message": {"content": "收束于成本口径。"}, "finish_reason": "stop"}]}))
    if i1a_judge({}, [r])["verdict"] != "PASS":
        fails.append("I1-A 有正文未判 PASS")

    # I2: CL 声明大于实收 -> FAIL；一致 -> PASS
    body = json.dumps({"choices": [{"message": {"content": "x" * 50}}]})
    r = _fake("I2-A", 200, body, {"content-length": str(len(body) + 500)})
    if i2a_judge({}, [r])["verdict"] != "FAIL":
        fails.append("I2-A 字节短缺未判 FAIL")
    r = _fake("I2-A", 200, body, {"content-length": str(len(body))})
    if i2a_judge({}, [r])["verdict"] != "PASS":
        fails.append("I2-A 字节完整未判 PASS")
    r = _fake("I2-C", 200, '{"choices":[{"message":{"content":"cut')
    v = i2c_judge({}, [r])
    if v["verdict"] != "FAIL":
        fails.append("I2-C 非法 JSON 未判 FAIL")

    # I3: incomplete + completed_at 非 null -> FAIL
    ev = {"type": "response.incomplete",
          "response": {"status": "incomplete", "completed_at": 1766500000,
                       "incomplete_details": {"reason": "max_output_tokens"}}}
    r = _fake("I3-A", 200, "")
    r.sse = [{"t_ms": 1, "event": "response.incomplete", "data": json.dumps(ev)}]
    if i3a_judge({}, [r])["verdict"] != "FAIL":
        fails.append("I3-A completed_at 非 null 未判 FAIL")
    ev["response"]["completed_at"] = None
    r.sse = [{"t_ms": 1, "event": "response.incomplete", "data": json.dumps(ev)}]
    if i3a_judge({}, [r])["verdict"] != "PASS":
        fails.append("I3-A completed_at=null 未判 PASS")
    r = _fake("I3-B", 200, json.dumps({"status": "incomplete", "completed_at": 1766500000}))
    if i3b_judge({}, [r])["verdict"] != "FAIL":
        fails.append("I3-B 非流式未判 FAIL")

    # I4: reasoning > output -> FAIL
    r = _fake("I4-B", 200, json.dumps({"status": "completed",
                                       "usage": {"input_tokens": 10, "output_tokens": 16384,
                                                 "total_tokens": 16394,
                                                 "output_tokens_details": {"reasoning_tokens": 19000}}}))
    if i4b_judge({}, [r])["verdict"] != "FAIL":
        fails.append("I4-B reasoning>output 未判 FAIL")
    r = _fake("I4-B", 200, json.dumps({"status": "completed",
                                       "usage": {"input_tokens": 10, "output_tokens": 100,
                                                 "total_tokens": 110,
                                                 "output_tokens_details": {"reasoning_tokens": 40}}}))
    if i4b_judge({}, [r])["verdict"] != "PASS":
        fails.append("I4-B 自洽未判 PASS")

    # I5: 无加密 -> FAIL；有 -> PASS
    r = _fake("I5-A", 200, json.dumps({"id": "resp_1", "output": [{"type": "reasoning", "summary": []}]}))
    if i5a_judge({}, [r])["verdict"] != "FAIL":
        fails.append("I5-A 缺 encrypted_content 未判 FAIL")
    r = _fake("I5-A", 200, json.dumps({"id": "resp_1", "output": [
        {"type": "reasoning", "encrypted_content": "gAAAA"}]}))
    if i5a_judge({}, [r])["verdict"] != "PASS":
        fails.append("I5-A 有密文未判 PASS")

    # I6: required 400 -> OBSERVE；指名 200 有 call -> PASS
    r = _fake("I6-A", 400, json.dumps({"error": {"type": "invalid_request_error", "message": "tool_choice=required"}}))
    if i6a_judge({}, [r])["verdict"] != "OBSERVE":
        fails.append("I6-A 400 未判 OBSERVE")
    r = _fake("I6-B", 200, json.dumps({"id": "r2", "output": [
        {"type": "function_call", "name": "get_weather", "call_id": "c1", "arguments": "{\"city\":\"杭州\"}"}]}))
    ctx = {}
    if i6b_judge(ctx, [r])["verdict"] != "PASS" or ctx.get("call_id") != "c1":
        fails.append("I6-B 未提取 call_id / 未判 PASS")

    # I7: 热请求 cached=0 -> FAIL；>0 -> PASS
    r = _fake("I7-B", 200, json.dumps({"usage": {"input_tokens": 2000, "output_tokens": 5,
                                                 "total_tokens": 2005,
                                                 "input_tokens_details": {"cached_tokens": 0}}}))
    if i7b_judge({}, [r])["verdict"] != "FAIL":
        fails.append("I7-B 未命中未判 FAIL")
    r = _fake("I7-B", 200, json.dumps({"usage": {"input_tokens": 2000, "output_tokens": 5,
                                                 "total_tokens": 2005,
                                                 "input_tokens_details": {"cached_tokens": 1792}}}))
    if i7b_judge({}, [r])["verdict"] != "PASS":
        fails.append("I7-B 命中未判 PASS")

    # I8: 404 -> OBSERVE；200 有 id -> PASS，且 ctx 注入
    r = _fake("I8-A", 404, json.dumps({"error": {"message": "not found"}}))
    if i8a_judge({}, [r])["verdict"] != "OBSERVE":
        fails.append("I8-A 404 未判 OBSERVE")
    ctx = {}
    r = _fake("I8-A", 200, json.dumps({"id": "conv_1"}))
    if i8a_judge(ctx, [r])["verdict"] != "PASS" or ctx.get("conv_id") != "conv_1":
        fails.append("I8-A 未注入 conv_id")
    r = _fake("I8-C", 200, json.dumps({"output": [{"content": [{"type": "output_text", "text": "蓝月亮"}]}]}))
    if i8c_judge({}, [r])["verdict"] != "PASS":
        fails.append("I8-C 记忆命中未判 PASS")

    # 429 -> BLOCKED
    r = _fake("I1-A", 429, json.dumps({"error": {"type": "exceeded_current_quota_error",
                                                 "message": "insufficient balance"}}))
    if i1a_judge({}, [r])["verdict"] != "BLOCKED":
        fails.append("429 未判 BLOCKED")

    # 稳定性合并：同 sig 两轮 -> stable；不同 -> UNSTABLE
    mk = lambda sig, v="PASS": {"id": "X", "item": 1, "desc": "", "verdict": v, "reason": "", "sig": sig}
    merged = merge_rounds([{"round": 1, "results": [mk({"a": 1})]},
                           {"round": 2, "results": [mk({"a": 1})]}])
    if not merged[0]["stable"]:
        fails.append("同 sig 两轮被判 UNSTABLE")
    merged = merge_rounds([{"round": 1, "results": [mk({"a": 1})]},
                           {"round": 2, "results": [mk({"a": 2})]}])
    if merged[0]["stable"] or merged[0]["verdict"] != "UNSTABLE":
        fails.append("异 sig 两轮未判 UNSTABLE")

    if fails:
        print("SELFTEST FAIL:")
        for f in fails:
            print("  -", f)
        return 1
    print(f"SELFTEST PASS：{len(CASES)} 用例 / 8 项 / {len(fails)} 失败项")
    return 0


def compare_reports(a: str, b: str) -> int:
    A = json.loads(Path(a).read_text(encoding="utf-8"))
    B = json.loads(Path(b).read_text(encoding="utf-8"))
    ia = {c["id"]: c for c in A["cases"]}
    ib = {c["id"]: c for c in B["cases"]}
    print(f"{'case':<7}{'item':<6}{A['target']:<12}{B['target']:<12}判定")
    rows = []
    for cid in ia:
        va = ia[cid]["verdict"]
        vb = ib.get(cid, {}).get("verdict", "MISSING")
        if va == "PASS" and vb == "PASS":
            tag = "一致通过"
        elif va == "FAIL" and vb == "FAIL":
            tag = "两侧同缺陷（对照价值低）"
        elif va == "PASS" and vb == "FAIL":
            tag = "★供应商独有缺陷"
        elif va == "FAIL" and vb == "PASS":
            tag = "供应商更严格/官方缺陷"
        elif "OBSERVE" in (va, vb) and "BLOCKED" not in (va, vb):
            tag = "对照缺失"
        elif "BLOCKED" in (va, vb):
            tag = "环境阻断"
        else:
            tag = "需人工看原文"
        rows.append((cid, ia[cid]["item"], va, vb, tag))
        print(f"{cid:<7}I{ia[cid]['item']:<5}{va:<12}{vb:<12}{tag}")
    print("\n按测试项：")
    items = {}
    for _, item, *_ in rows:
        items.setdefault(item, []).append(_)
    for it in sorted(items):
        ca = [r for r in rows if r[1] == it]
        print(f"  I{it}: A={[x[2] for x in ca]} B={[x[3] for x in ca]}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
