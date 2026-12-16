# -*- coding: utf-8 -*-
"""工具调用参数残留上游 XML 标签探针（Ant Messages / OpenAI Chat 双协议）

背景
----
客户报障：tool_calls 的参数值里被塞进上游 XML 闭合标签，形态如
    {"city": "Beijing</antml:parameter>\\n</antml:invoke>"}
即网关把 <antml:invoke>/<antml:parameter> 这层 Anthropic 原生工具调用外壳
剥掉时没剥干净，尾巴进了参数值。

两条链路的差别（本探针两种都支持）
----------------------------------
  messages（tools 顶层声明） 上游返原生 content_block(tool_use) + input_json_delta，
                             网关只做转发拼装，没有"从文本剥 XML"的动作。
  chat（tools 塞在 system 消息里）协议层没声明工具，模型在正文里吐 <antml:*> XML，
                             网关要用文本兜底解析合成 tool_calls —— 闭合标签就漏在这。
      => chat 链路额外抓 delta.content，检查 XML 是否原样留在正文里。

用法
----
    # messages 协议内置场景
    python scripts/probe_antml_leak.py --channel 448
    # chat 协议 + 客户原始 body 原样回放
    python scripts/probe_antml_leak.py --channels 448,408,331,166 \
        --path /v1/chat/completions --body _tasks/antml_client_body.json
    python scripts/probe_antml_leak.py --channel 448 --body x.json --dry-run

退出码
------
    0  收到 HTTP 响应并完成判定（有泄漏也是 0，泄漏写在证据 JSON 里）
    2  连接/传输异常，没拿到响应
    3  参数错误
"""
from __future__ import annotations

import argparse
import http.client
import json
import os
import re
import ssl
import sys
import time
import winreg
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_HOST = "pinducloud.com.cn"
DEFAULT_PORT = 443
DEFAULT_MODEL = "kimi-k3"

# 上游 XML 外壳标签：出现在参数值/正文里就是泄漏。
# 第二分支是「任意 XML 闭合标签」——模型方言不止一种（实测出现过 </city> </string>
# </name> </parameter> </invoke> </function_calls> </antml:parameter>），
# 只按白名单匹配会漏判（448 的 </string> 就是这样被漏掉的）。
TAG_RE = re.compile(
    r"</?\s*(?:antml:)?(?:parameter|invoke|function_calls|function_results|"
    r"tool_use|tool_result|antml)\b[^>]*>"
    # 任意闭合标签：标签名里还出现过空格（448 实测 </City argument>），
    # 所以不能用 [\w:.\-]* 限死字符集，放宽到「</ 开头、<> 之间不超过 40 字符」。
    r"|</\s*[A-Za-z][^<>]{0,40}>",
    re.I,
)
PLAIN_RE = re.compile(r"antml:|</\s*(?:parameter|invoke)\s*>", re.I)


# --------------------------------------------------------------------------- #
# 凭据 / 请求体
# --------------------------------------------------------------------------- #
def get_admin_key() -> str:
    for n in ("NEWAPI_ADMIN_KEY", "NEWAPI_ADMIN_TOKEN"):
        v = os.environ.get(n)
        if v:
            return v
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Environment") as reg:
            for n in ("NEWAPI_ADMIN_KEY", "NEWAPI_ADMIN_TOKEN", "NEWAPI_KEY", "API_KEY"):
                try:
                    return winreg.QueryValueEx(reg, n)[0]
                except OSError:
                    continue
    except OSError:
        pass
    raise RuntimeError("未找到管理员 Key（NEWAPI_ADMIN_KEY / NEWAPI_ADMIN_TOKEN）")


def base_key(raw: str) -> str:
    """剥掉历史 pin 后缀，还原管理员基础 Key"""
    if raw.startswith("sk-"):
        p = raw.split("-")
        if len(p) >= 3 and p[-1].isdigit():
            return "-".join(p[:-1])
    return raw


def build_messages_body(model: str, stream: bool) -> dict:
    """客户 chat body 的 messages 协议等价形态：
    - 两条 system 合并：正文进 system，tools 提到顶层
    - tool_choice: required -> {"type": "any"}
    - 去掉 stream_options（messages 协议流式 usage 默认随事件下发）
    """
    return {
        "model": model,
        "system": "请实际调用用户要求的工具；严格使用工具定义中的参数，不要编造结果。",
        "messages": [
            {
                "role": "user",
                "content": "请调用 get_status 查询 Beijing 状态，city 必须精确为 Beijing。",
            }
        ],
        "tools": [
            {
                "name": "get_status",
                "description": "查询指定城市当前状态，必须实际调用工具。",
                "input_schema": {
                    "type": "object",
                    "properties": {"city": {"type": "string"}},
                    "required": ["city"],
                },
            }
        ],
        "tool_choice": {"type": "any"},
        "max_tokens": 1024,
        "stream": stream,
        "thinking": {"type": "enabled"},
    }


def is_chat_path(path: str) -> bool:
    return "chat/completions" in path


# --------------------------------------------------------------------------- #
# HTTP
# --------------------------------------------------------------------------- #
def post(host: str, port: int, path: str, key: str, body: dict, timeout: float):
    data = json.dumps(body, ensure_ascii=False).encode("utf-8")
    headers = {
        "Content-Type": "application/json",
        "Accept": "text/event-stream" if body.get("stream") else "application/json",
        "Content-Length": str(len(data)),
        "Authorization": f"Bearer {key}",
        "x-api-key": key,
        "anthropic-version": "2023-06-01",
    }
    ctx = ssl.create_default_context()
    if port == 443:
        conn = http.client.HTTPSConnection(host, port, timeout=timeout, context=ctx)
    else:
        conn = http.client.HTTPConnection(host, port, timeout=timeout)
    t0 = time.time()
    conn.request("POST", path, body=data, headers=headers)
    resp = conn.getresponse()
    raw = resp.read()
    elapsed = round(time.time() - t0, 2)
    hdrs = {k.lower(): v for k, v in resp.getheaders()}
    conn.close()
    return resp.status, hdrs, raw.decode("utf-8", "replace"), elapsed


def iter_sse(text: str):
    """逐条吐 SSE data JSON；非 SSE 文本直接忽略"""
    for line in text.splitlines():
        line = line.strip()
        if not line.startswith("data:"):
            continue
        payload = line[5:].strip()
        if not payload or payload == "[DONE]":
            continue
        try:
            yield json.loads(payload)
        except Exception:
            continue


# --------------------------------------------------------------------------- #
# 判定
# --------------------------------------------------------------------------- #
def find_leaks(*pairs) -> list[dict]:
    """pairs: (where, text) 若干组；两轮匹配：先标签，再裸 antml:/闭合尖括号"""
    out = []
    for where, txt in pairs:
        if not txt:
            continue
        hit = False
        for m in TAG_RE.finditer(txt):
            hit = True
            s, e = m.span()
            out.append({"where": where, "tag": m.group(0),
                        "ctx": txt[max(0, s - 24): min(len(txt), e + 24)]})
        if not hit:
            m = PLAIN_RE.search(txt)
            if m:
                out.append({"where": where, "tag": m.group(0),
                            "ctx": txt[max(0, m.start() - 24): min(len(txt), m.end() + 24)]})
    return out


def _base(status: int, hdrs: dict, raw_text: str) -> dict:
    return {
        "status": status,
        "request_id": hdrs.get("x-oneapi-request-id") or hdrs.get("x-request-id") or "",
        "channel_hdr": hdrs.get("x-oneapi-channel") or hdrs.get("x-channel-id") or "",
        "tool_uses": [],
        "leaks": [],
        "stop_reason": None,
        "usage": {},
        "error": None,
        "body_head": raw_text[:300],
        "content_text": "",
        "reasoning_text": "",
    }


def judge_anthropic(status: int, hdrs: dict, raw_text: str, stream: bool) -> dict:
    res = _base(status, hdrs, raw_text)
    if status != 200:
        res["leaks"] = find_leaks(("response_body", raw_text))
        return res

    if stream:
        blocks: dict[int, dict] = {}
        usage: dict = {}
        err = None
        for d in iter_sse(raw_text):
            t = d.get("type")
            if t == "message_start":
                usage.update((d.get("message") or {}).get("usage") or {})
            elif t == "content_block_start":
                idx = d.get("index", 0)
                cb = d.get("content_block") or {}
                blocks[idx] = {"type": cb.get("type"), "id": cb.get("id"), "name": cb.get("name"),
                               "partials": [], "text": "", "thinking": ""}
            elif t == "content_block_delta":
                idx = d.get("index", 0)
                b = blocks.setdefault(idx, {"type": None, "partials": [], "text": "", "thinking": ""})
                dl = d.get("delta") or {}
                dt = dl.get("type")
                if dt == "input_json_delta":
                    b["partials"].append(dl.get("partial_json") or "")
                elif dt == "text_delta":
                    b["text"] += dl.get("text") or ""
                else:
                    b["thinking"] += dl.get("thinking") or ""
            elif t == "message_delta":
                dl = d.get("delta") or {}
                if dl.get("stop_reason"):
                    res["stop_reason"] = dl["stop_reason"]
                if d.get("usage"):
                    usage.update(d["usage"])
            elif t == "error":
                err = d
        res["usage"], res["error"] = usage, err
        res["content_text"] = "".join(b.get("text") or "" for b in blocks.values())
        for idx in sorted(blocks):
            b = blocks[idx]
            if b.get("type") != "tool_use":
                continue
            raw_parts = "".join(b.get("partials") or [])
            try:
                parsed = json.loads(raw_parts) if raw_parts.strip() else None
            except Exception:
                parsed = None
            res["tool_uses"].append({
                "index": idx, "id": b.get("id"), "name": b.get("name"),
                "partial_frames": len(b.get("partials") or []),
                "raw_partial_json": raw_parts,
                "raw_has_leak": bool(find_leaks(("raw", raw_parts))),
                "parsed_input": parsed,
            })
            res["leaks"].extend(find_leaks(
                ("raw_partial_json", raw_parts),
                ("tool_use.input", json.dumps(parsed, ensure_ascii=False) if parsed else ""),
            ))
        res["leaks"].extend(find_leaks(("content_text", res["content_text"])))
    else:
        d = json.loads(raw_text) if raw_text.strip() else {}
        res["stop_reason"] = d.get("stop_reason")
        res["usage"] = d.get("usage") or {}
        res["error"] = d.get("error")
        for i, cb in enumerate(d.get("content") or []):
            if cb.get("type") != "tool_use":
                continue
            inp = cb.get("input")
            res["tool_uses"].append({"index": i, "id": cb.get("id"), "name": cb.get("name"),
                                     "partial_frames": 0, "raw_partial_json": "",
                                     "parsed_input": inp})
            res["leaks"].extend(find_leaks(
                ("tool_use.input", json.dumps(inp, ensure_ascii=False) if inp else "")))
    return res


def judge_chat(status: int, hdrs: dict, raw_text: str, stream: bool) -> dict:
    res = _base(status, hdrs, raw_text)
    if status != 200:
        res["leaks"] = find_leaks(("response_body", raw_text))
        return res

    if stream:
        slots: dict[int, dict] = {}
        usage: dict = {}
        content: list[str] = []
        reasoning: list[str] = []
        err = None
        for d in iter_sse(raw_text):
            if d.get("error"):
                err = d["error"] if isinstance(d["error"], dict) else {"message": str(d["error"])}
            for ch in d.get("choices") or []:
                dl = ch.get("delta") or {}
                if dl.get("content"):
                    content.append(dl["content"])
                if dl.get("reasoning_content"):
                    reasoning.append(dl["reasoning_content"])
                for tc in dl.get("tool_calls") or []:
                    i = tc.get("index", 0)
                    s = slots.setdefault(i, {"id": "", "name": "", "args_parts": []})
                    if tc.get("id"):
                        s["id"] = tc["id"]
                    fn = tc.get("function") or {}
                    if fn.get("name") and fn["name"] != s["name"]:
                        s["name"] += fn["name"]
                    if fn.get("arguments") is not None:
                        s["args_parts"].append(fn["arguments"])
                if ch.get("finish_reason"):
                    res["stop_reason"] = ch["finish_reason"]
            if d.get("usage"):
                usage.update(d["usage"])
        res["usage"], res["error"] = usage, err
        res["content_text"] = "".join(content)
        res["reasoning_text"] = "".join(reasoning)
        for i in sorted(slots):
            s = slots[i]
            raw_args = "".join(s["args_parts"])
            try:
                parsed = json.loads(raw_args) if raw_args.strip() else None
            except Exception:
                parsed = None
            res["tool_uses"].append({
                "index": i, "id": s["id"], "name": s["name"],
                "partial_frames": len(s["args_parts"]),
                "raw_partial_json": raw_args,
                "raw_has_leak": bool(find_leaks(("raw", raw_args))),
                "parsed_input": parsed,
            })
            res["leaks"].extend(find_leaks(
                ("tool_calls.function.arguments(raw)", raw_args),
                ("tool_calls.function.arguments(parsed)", json.dumps(parsed, ensure_ascii=False) if parsed else ""),
            ))
        res["leaks"].extend(find_leaks(("delta.content", res["content_text"])))
    else:
        d = json.loads(raw_text) if raw_text.strip() else {}
        res["error"] = d.get("error")
        for ch in d.get("choices") or []:
            if ch.get("finish_reason"):
                res["stop_reason"] = ch["finish_reason"]
            m = ch.get("message") or {}
            res["content_text"] += m.get("content") or ""
            res["reasoning_text"] += m.get("reasoning_content") or ""
            for i, tc in enumerate(m.get("tool_calls") or []):
                fn = tc.get("function") or {}
                raw_args = fn.get("arguments") or ""
                try:
                    parsed = json.loads(raw_args) if raw_args.strip() else None
                except Exception:
                    parsed = None
                res["tool_uses"].append({"index": i, "id": tc.get("id"), "name": fn.get("name"),
                                         "partial_frames": 0, "raw_partial_json": raw_args,
                                         "raw_has_leak": bool(find_leaks(("raw", raw_args))),
                                         "parsed_input": parsed})
                res["leaks"].extend(find_leaks(
                    ("tool_calls.function.arguments(raw)", raw_args),
                    ("tool_calls.function.arguments(parsed)",
                     json.dumps(parsed, ensure_ascii=False) if parsed else ""),
                ))
        res["usage"] = d.get("usage") or {}
        res["leaks"].extend(find_leaks(("message.content", res["content_text"])))
    return res


# --------------------------------------------------------------------------- #
def main() -> int:
    ap = argparse.ArgumentParser(description="工具调用参数残留 antml 标签探针")
    ap.add_argument("--channel", help="单个渠道号")
    ap.add_argument("--channels", help="逗号分隔的渠道号，如 448,408,331,166")
    ap.add_argument("--model", help=f"覆盖请求体里的 model（默认 messages 场景 {DEFAULT_MODEL}）")
    ap.add_argument("--body", help="请求体 JSON 文件（原样发送，不再内置生成）")
    ap.add_argument("--samples", type=int, default=1, help="每渠道采样次数（默认 1）")
    ap.add_argument("--no-stream", action="store_true", help="非流式")
    ap.add_argument("--host", default=DEFAULT_HOST)
    ap.add_argument("--port", type=int, default=DEFAULT_PORT)
    ap.add_argument("--path", help="默认 /v1/messages；chat 场景传 /v1/chat/completions")
    ap.add_argument("--timeout", type=float, default=180.0)
    ap.add_argument("--out", default="_tasks/antml_evidence", help="证据目录")
    ap.add_argument("--dry-run", action="store_true", help="只打印请求体，不发请求")
    args = ap.parse_args()

    chans = []
    if args.channel:
        chans.append(args.channel.strip())
    if args.channels:
        chans += [c.strip() for c in args.channels.split(",") if c.strip()]
    if not chans:
        print("ERROR 需要 --channel 或 --channels", file=sys.stderr)
        return 3

    if args.body:
        body = json.loads(Path(args.body).read_text(encoding="utf-8"))
        if args.model:
            body["model"] = args.model
        if args.no_stream:
            body["stream"] = False
    else:
        body = build_messages_body(args.model or DEFAULT_MODEL, not args.no_stream)

    # 未显式给 --path：外置 body 视为 chat 原样回放，否则走内置 messages 场景
    path = args.path or ("/v1/chat/completions" if args.body else "/v1/messages")
    chat = is_chat_path(path)
    stream = bool(body.get("stream", not args.no_stream))

    if args.dry_run:
        print(f"POST {path}  host={args.host}:{args.port}  stream={stream}  proto={'chat' if chat else 'messages'}")
        print(json.dumps(body, ensure_ascii=False, indent=2))
        return 0

    key0 = base_key(get_admin_key())
    out_dir = ROOT / args.out
    out_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    worst = 0

    for ch in chans:
        key = f"{key0}-{ch}"
        print(f"\n===== channel {ch}  model={body.get('model')}  "
              f"proto={'chat' if chat else 'messages'}  stream={stream} =====")
        for i in range(args.samples):
            try:
                status, hdrs, text, elapsed = post(args.host, args.port, path, key, body, args.timeout)
            except Exception as e:
                print(f"  [s{i}] TRANSPORT ERROR {type(e).__name__}: {e}")
                worst = 2
                continue

            res = (judge_chat if chat else judge_anthropic)(status, hdrs, text, stream)
            res.update({"channel": ch, "model": body.get("model"), "path": path,
                        "stream": stream, "sample": i, "elapsed_s": elapsed,
                        "ts": datetime.now().isoformat(timespec="seconds"),
                        "request_body": body})
            fp = out_dir / f"antml_ch{ch}_s{i}_{stamp}.json"
            fp.write_text(json.dumps(res, ensure_ascii=False, indent=2), encoding="utf-8")

            names = [t.get("name") for t in res["tool_uses"]]
            print(f"  [s{i}] http={status} finish={res['stop_reason']} "
                  f"tool_calls={names or '无'} frames={[t['partial_frames'] for t in res['tool_uses']]} {elapsed}s")
            for t in res["tool_uses"]:
                print(f"        arguments(raw) = {t['raw_partial_json']!r}")
                print(f"        arguments(parsed) = {json.dumps(t['parsed_input'], ensure_ascii=False)}")
            ct = res["content_text"] or ""
            if ct.strip():
                print(f"        content_len={len(ct)}  head={ct[:200]!r}")
            if res["leaks"]:
                print(f"        !! LEAK 命中 {len(res['leaks'])} 处")
                for lk in res["leaks"]:
                    print(f"           [{lk['where']}] {lk['tag']!r}  ...{lk['ctx']!r}")
            elif res["tool_uses"]:
                print("        OK 参数串无 antml/parameter/invoke 标签残留")
            elif ct.strip():
                print("        注意：无 tool_calls，正文见上（tools 未生效或模型未调工具）")
            if res["error"]:
                print(f"        ERROR: {json.dumps(res['error'], ensure_ascii=False)[:400]}")
            if status != 200:
                print(f"        body_head: {res['body_head'][:300]!r}")
            print(f"        证据 {fp.relative_to(ROOT).as_posix()}")
    return worst


if __name__ == "__main__":
    raise SystemExit(main())
