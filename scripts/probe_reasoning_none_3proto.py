#!/usr/bin/env python
# -*- coding: utf-8 -*-
r"""思考参数 none · 三协议表现对照探针（渠道 vs 官方基准，保留完整请求/响应/响应头）。

只回答一个问题：把「思考 / 推理」显式关掉时，三个协议在网关上的实际表现是什么，
与官方基准渠道（166 Moonshot 原厂）是否一致。

矩阵（每个渠道）:
    messages : on(thinking.type=enabled) / disabled(thinking.type=disabled) /
               effort_none(只发 reasoning.effort=none，即用 OpenAI 字段名打 Anthropic 协议)
    responses: on(reasoning.effort=high) / none(reasoning.effort=none)
    chat     : on(reasoning_effort=high) / none(reasoning_effort=none)

每个请求都完整落盘：请求体、HTTP 状态、完整响应头、完整响应体、思考证据。

用法:
    python scripts/probe_reasoning_none_3proto.py \
        --channels 515,354,166 --model kimi-k3.1-pro \
        --out-dir reports/_reasoning_none_3proto

凭据只从 scripts/site_creds.py 解析（env -> HKCU\Environment -> .secrets/sites.env），
Key 由「站点测试令牌 + -<渠道号>」拼成 Pin Key，不落命令行、不进输出。
"""
from __future__ import annotations

import argparse
import json
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))
import site_creds  # noqa: E402

try:  # ticket 子进程按 utf-8 抓输出，避免 cp936 乱码
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")
except Exception:  # pragma: no cover
    pass

MODEL = "kimi-k3.1-pro"
GATEWAY = "https://pinducloud.com.cn"
PATHS = {
    "messages": "/v1/messages",
    "responses": "/v1/responses",
    "chat": "/v1/chat/completions",
}

# 需要多步推导的小题：思考型模型默认会先想，便于观察「关没关掉」
QUESTION = "nums=[3,34,4,12,5,2]，判断是否存在子集和等于 9，给出一个子集。"


# --------------------------------------------------------------------------- #
# 请求体
# --------------------------------------------------------------------------- #
def build_body(proto: str, variant: str, question: str = QUESTION) -> dict:
    if proto == "messages":
        body = {
            "model": MODEL,
            "messages": [{"role": "user", "content": question}],
            "max_tokens": 1024,
            "stream": False,
        }
        if variant == "on":
            body["thinking"] = {"type": "enabled", "budget_tokens": 2048}
        elif variant == "disabled":
            body["thinking"] = {"type": "disabled"}
        elif variant == "effort_none":
            # 故意用 OpenAI 侧字段名打 Anthropic 协议：验证网关是「校验」还是「静默丢弃」
            body["reasoning"] = {"effort": "none"}
        return body

    if proto == "responses":
        body = {
            "model": MODEL,
            "input": question,
            "max_output_tokens": 1024,
            "stream": False,
        }
        if variant == "on":
            body["reasoning"] = {"effort": "high"}
        elif variant == "none":
            body["reasoning"] = {"effort": "none"}
        return body

    body = {
        "model": MODEL,
        "messages": [{"role": "user", "content": question}],
        "max_tokens": 1024,
        "stream": False,
    }
    if variant == "on":
        body["reasoning_effort"] = "high"
    elif variant == "none":
        body["reasoning_effort"] = "none"
    return body


VARIANTS = {
    "messages": ["on", "disabled", "effort_none"],
    "responses": ["on", "none"],
    "chat": ["on", "none"],
}


# --------------------------------------------------------------------------- #
# 传输
# --------------------------------------------------------------------------- #
def pinned_key(raw: str, channel: str) -> str:
    base = (raw or "").strip()
    parts = base.split("-")
    if len(parts) >= 3 and parts[-1].isdigit():
        base = "-".join(parts[:-1])
    return "%s-%s" % (base, channel)


def post(path: str, key: str, body: dict, timeout: int = 300):
    data = json.dumps(body, ensure_ascii=False).encode("utf-8")
    headers = {
        "Content-Type": "application/json",
        "Accept": "application/json",
        "Authorization": "Bearer " + key,
        "x-api-key": key,
        "anthropic-version": "2023-06-01",
    }
    req = urllib.request.Request(GATEWAY + path, data=data, headers=headers, method="POST")
    t0 = time.time()
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            raw = r.read().decode("utf-8", "replace")
            return r.status, dict(r.headers.items()), raw, round((time.time() - t0) * 1000)
    except urllib.error.HTTPError as e:
        raw = e.read().decode("utf-8", "replace")
        return e.code, dict(e.headers.items()), raw, round((time.time() - t0) * 1000)
    except Exception as e:  # noqa: BLE001
        return 0, {}, "EXC %s: %s" % (type(e).__name__, e), round((time.time() - t0) * 1000)


# --------------------------------------------------------------------------- #
# 证据提取
# --------------------------------------------------------------------------- #
def err_text(raw: str) -> str:
    try:
        obj = json.loads(raw)
    except Exception:
        return raw[:300]
    err = obj.get("error")
    if isinstance(err, dict):
        return str(err.get("message") or err)[:300]
    if isinstance(err, str):
        return err[:300]
    return raw[:300]


def analyze(proto: str, status: int, raw: str, ms: int) -> dict:
    out = {
        "status": status,
        "ms": ms,
        "thinking_detected": None,
        "thinking_chars": None,
        "reasoning_tokens": None,
        "blocks": [],
        "text_head": "",
        "thinking_head": "",
        "usage": {},
        "error": None,
        "model_echo": None,
    }
    if status != 200:
        out["error"] = err_text(raw)
        return out
    try:
        obj = json.loads(raw)
    except Exception as e:  # noqa: BLE001
        out["error"] = "回包非 JSON: %s | %s" % (e, raw[:200])
        return out

    out["model_echo"] = obj.get("model")
    usage = obj.get("usage") or {}
    out["usage"] = usage

    if proto == "messages":
        blocks = obj.get("content") or []
        out["blocks"] = [
            {"type": b.get("type"),
             "text_len": len(b.get("text") or ""),
             "thinking_len": len(b.get("thinking") or ""),
             "signature_len": len(b.get("signature") or "")}
            for b in blocks if isinstance(b, dict)
        ]
        think = "".join(b.get("thinking") or "" for b in blocks
                        if isinstance(b, dict) and b.get("type") == "thinking")
        text = "".join(b.get("text") or "" for b in blocks
                       if isinstance(b, dict) and b.get("type") == "text")
        out["thinking_detected"] = bool(think)
        out["thinking_chars"] = len(think)
        out["thinking_head"] = think[:160]
        out["text_head"] = text[:160]
        out["stop_reason"] = obj.get("stop_reason")
        det = usage.get("output_tokens_details") or {}
        out["reasoning_tokens"] = det.get("thinking_tokens", det.get("reasoning_tokens"))

    elif proto == "responses":
        items = obj.get("output") or []
        out["blocks"] = [{"type": it.get("type")} for it in items if isinstance(it, dict)]
        summ, txt = "", ""
        for it in items:
            if not isinstance(it, dict):
                continue
            if it.get("type") == "reasoning":
                for s in it.get("summary") or []:
                    summ += s.get("text") or ""
                out["encrypted_content"] = bool(it.get("encrypted_content"))
            elif it.get("type") == "message":
                for c in it.get("content") or []:
                    txt += c.get("text") or ""
        out["thinking_detected"] = any(
            isinstance(it, dict) and it.get("type") == "reasoning" for it in items)
        out["thinking_chars"] = len(summ)
        out["thinking_head"] = summ[:160]
        out["text_head"] = txt[:160]
        det = usage.get("output_tokens_details") or {}
        out["reasoning_tokens"] = det.get("reasoning_tokens")
        out["status_field"] = obj.get("status")

    else:  # chat
        choice = (obj.get("choices") or [{}])[0]
        msg = choice.get("message") or {}
        think = msg.get("reasoning_content") or msg.get("reasoning") or ""
        if isinstance(think, dict):
            think = json.dumps(think, ensure_ascii=False)
        text = msg.get("content") or ""
        out["blocks"] = [{"type": "message",
                          "keys": list(msg.keys())}]
        out["thinking_detected"] = bool(think)
        out["thinking_chars"] = len(think)
        out["thinking_head"] = think[:160]
        out["text_head"] = text[:160]
        out["finish_reason"] = choice.get("finish_reason")
        det = usage.get("completion_tokens_details") or {}
        out["reasoning_tokens"] = det.get("reasoning_tokens")
    return out


# --------------------------------------------------------------------------- #
# 主流程
# --------------------------------------------------------------------------- #
def main(argv: list[str]) -> int:
    global MODEL
    ap = argparse.ArgumentParser(description="思考参数 none 三协议对照探针")
    ap.add_argument("--channels", default="515,354,166",
                    help="逗号分隔渠道号，默认 515,354,166（166=官方基准）")
    ap.add_argument("--model", default=None, help="缺省 kimi-k3.1-pro")
    ap.add_argument("--out-dir", default="reports/_reasoning_none_3proto")
    ap.add_argument("--timeout", type=int, default=300)
    ap.add_argument("--dry-run", action="store_true")
    a = ap.parse_args(argv)

    global MODEL
    MODEL = a.model or MODEL
    channels = [c.strip() for c in a.channels.split(",") if c.strip()]
    tok = site_creds.resolve("cn", "token")
    if not tok:
        print("ERROR 未解析到测试令牌（PINDU_CN_TOKEN）", file=sys.stderr)
        return 2

    out_dir = Path(a.out_dir)
    if not out_dir.is_absolute():
        out_dir = ROOT / out_dir
    out_dir.mkdir(parents=True, exist_ok=True)

    print("gateway=%s  model=%s  channels=%s" % (GATEWAY, MODEL, channels))
    total = 0
    for ch in channels:
        key = pinned_key(tok, ch)
        rows = []
        for proto in ("messages", "responses", "chat"):
            for variant in VARIANTS[proto]:
                body = build_body(proto, variant)
                if a.dry_run:
                    print("%-4s %-9s %-11s %s" % (ch, proto, variant,
                                                  json.dumps(body, ensure_ascii=False)))
                    continue
                status, headers, raw, ms = post(PATHS[proto], key, body, a.timeout)
                rec = analyze(proto, status, raw, ms)
                rec.update({"channel": ch, "protocol": proto, "variant": variant,
                            "request_body": body, "headers": headers,
                            "raw": raw[:40000], "raw_length": len(raw)})
                rows.append(rec)
                total += 1
                print("%-4s %-9s %-11s HTTP %-4s think=%-5s r_tok=%-5s %s"
                      % (ch, proto, variant, status,
                         rec.get("thinking_detected"), rec.get("reasoning_tokens"),
                         (rec.get("error") or "")[:70]))
        if a.dry_run:
            continue
        payload = {
            "meta": {
                "probe": "reasoning_none_3proto",
                "gateway": GATEWAY,
                "channel": ch,
                "model": MODEL,
                "question": QUESTION,
                "requests": len(rows),
                "captured_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
            },
            "rows": rows,
        }
        f = out_dir / ("ch%s.json" % ch)
        f.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        print("  -> %s" % f)

    print("done: %d requests" % total)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
