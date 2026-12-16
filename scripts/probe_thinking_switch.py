#!/usr/bin/env python
# -*- coding: utf-8 -*-
r"""思考开关探针（参数化，按渠道 + 模型复用）。

用途：回答「某渠道某模型的思考能不能关掉」——只发非流式 OpenAI chat 请求，
每个变体只改「关思考」相关参数，其余完全一致，比较 reasoning_content 与
usage.completion_tokens_details.reasoning_tokens 是否归零。

用法：
    python scripts/probe_thinking_switch.py --channel 448 --model kimi-k3
    python scripts/probe_thinking_switch.py --channel 448 --model kimi-k3 \
        --variants baseline,thinking_disabled,enable_thinking_false,ctk_thinking_false \
        --out _tasks/448_thinking_switch/results.json
    python scripts/probe_thinking_switch.py --list            # 列出可用变体
    python scripts/probe_thinking_switch.py --dry-run         # 只打印请求体，不发请求

凭据：一律走 scripts/site_creds.py（env -> HKCU\Environment -> .secrets/sites.env），
Key 由「站点测试令牌 + -<渠道号>」拼成 NewAPI Pin Key，不落命令行、不进输出。

判定口径（每个变体）：
    thinking_present  = 回包 message.reasoning_content 非空
    reasoning_tokens  = usage.completion_tokens_details.reasoning_tokens
    thinking_off_ok   = not thinking_present and not reasoning_tokens
只有 thinking_off_ok=True 才算「这个参数真把思考关掉了」。

退出码：0 = 所有变体都拿到了完整回包（含 HTTP 4xx/5xx，那也算拿到了）；
        2 = 配置/参数错误（渠道未配令牌、变体名拼错等）。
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

try:  # 让 ticket 子进程按 utf-8 抓取输出，避免 cp936 乱码
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")
except Exception:  # pragma: no cover
    pass

# 能"关思考"的候选参数（键 = 变体名，值 = 注入请求体的字段）
VARIANTS: dict[str, dict] = {
    "baseline": {},                                        # 对照：不传任何开关
    "thinking_disabled": {"thinking": {"type": "disabled"}},  # OpenAI/Anthropic 通用写法
    "enable_thinking_false": {"enable_thinking": False},      # 旧 Moonshot/vLLM 写法
    "ctk_thinking_false": {"chat_template_kwargs": {"thinking": False}},
    "ctk_enable_thinking_false": {"chat_template_kwargs": {"enable_thinking": False}},
    "effort_none": {"reasoning_effort": "none"},
}

DEFAULT_VARIANTS = "baseline,thinking_disabled,enable_thinking_false,ctk_thinking_false"

# 需要多步推导的小题：即使题目很简单，思考型模型默认也会先想
QUESTION = "9.11 和 9.9 哪个大？先说明理由，再给结论。"


def pinned_key(site: str, channel: str) -> str:
    tok = site_creds.resolve(site, "token")
    if not tok:
        raise SystemExit("ERROR 未配置 %s 站测试令牌（PINDU_%s_TOKEN）" % (site, site.upper()))
    tok = tok.strip()
    # 历史令牌可能已带 -<数字> 后缀，先剥掉再拼目标渠道
    head, sep, tail = tok.rpartition("-")
    if sep and tail.isdigit():
        tok = head
    return "%s-%s" % (tok, channel)


def build_body(model: str, extra: dict, question: str, max_tokens: int) -> dict:
    body = {
        "model": model,
        "messages": [{"role": "user", "content": question}],
        "max_tokens": max_tokens,
        "stream": False,
    }
    body.update(extra)
    return body


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """禁止跟随重定向。

    urllib 跟 301/302 时会把 POST 改写成 GET（标准行为），于是
    「http://www.xxx 的 POST」会变成「https://www.xxx 的 GET」，站点回
    `Invalid URL (GET /v1/chat/completions)` —— 看起来像路径不存在，
    实际是传输层把方法换了。这里直接拒跟，让 3xx 原样暴露。
    """

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: D102
        return None


_OPENER = urllib.request.build_opener(_NoRedirect)


def post(url: str, key: str, body: dict, timeout: int) -> tuple[int, str, int]:
    req = urllib.request.Request(
        url,
        data=json.dumps(body, ensure_ascii=False).encode("utf-8"),
        headers={
            "Content-Type": "application/json",
            "Authorization": "Bearer " + key,
            "Accept": "application/json",
        },
        method="POST",
    )
    t0 = time.time()
    try:
        with _OPENER.open(req, timeout=timeout) as r:
            raw = r.read().decode("utf-8", "replace")
            return r.status, raw, int((time.time() - t0) * 1000)
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode("utf-8", "replace"), int((time.time() - t0) * 1000)
    except Exception as e:  # noqa: BLE001  传输层故障
        return 0, "EXC %s: %s" % (type(e).__name__, e), int((time.time() - t0) * 1000)


def err_text(raw: str) -> str:
    try:
        obj = json.loads(raw)
    except Exception:
        return raw[:220]
    err = obj.get("error")
    if isinstance(err, dict):
        return str(err.get("message") or err)[:220]
    if isinstance(err, str):
        return err[:220]
    return (raw[:220] if not err else str(err)[:220])


def analyze(status: int, raw: str, ms: int, variant: str) -> dict:
    rec: dict = {"variant": variant, "http": status, "ms": ms,
                 "raw_chars": len(raw), "raw_bytes": len(raw.encode("utf-8"))}
    if len(raw) <= 200_000:  # 原文留档：报告要能贴出完整请求/响应
        rec["raw_response"] = raw
    if status != 200:
        rec["error"] = err_text(raw)
        if 300 <= status < 400:
            rec["error"] = "[3xx 未跟随，换 https 入口重发] " + rec["error"]
        rec["thinking_off_ok"] = None
        return rec
    try:
        obj = json.loads(raw)
    except Exception:
        rec["error"] = "回包非 JSON: " + raw[:160]
        rec["thinking_off_ok"] = None
        return rec

    choice = (obj.get("choices") or [{}])[0]
    msg = choice.get("message") or {}
    usage = obj.get("usage") or {}
    details = usage.get("completion_tokens_details") or {}
    think = msg.get("reasoning_content")
    content = msg.get("content")
    r_tokens = details.get("reasoning_tokens")
    rec.update({
        "message_keys": list(msg.keys()),
        "thinking_key_present": "reasoning_content" in msg,
        "thinking_present": bool(think),
        "thinking_chars": len(think or ""),
        "thinking_preview": (think or "")[:160],
        "thinking_full": think or "",
        "content_chars": len(content or ""),
        "content_preview": (content or "")[:160],
        "content_full": content or "",
        "finish_reason": choice.get("finish_reason"),
        "usage": usage,
        "reasoning_tokens": r_tokens,
        "prompt_tokens": usage.get("prompt_tokens"),
        "completion_tokens": usage.get("completion_tokens"),
        "model": obj.get("model"),
        "thinking_off_ok": (not think) and not r_tokens,
    })
    return rec


def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(description="思考开关探针（OpenAI chat 非流式）")
    ap.add_argument("--site", default="cn", help="站点：cn / global / video（默认 cn）")
    ap.add_argument("--base", default="", help="覆盖站点根地址（如 https://pinducloud.com.cn；http 入口会 301 换方法）")
    ap.add_argument("--channel", help="渠道号（拼进 Pin Key）")
    ap.add_argument("--model", help="模型名，如 kimi-k3")
    ap.add_argument("--variants", default=DEFAULT_VARIANTS, help="逗号分隔变体名，--list 可看全部")
    ap.add_argument("--body-file", default="", help="直接发这个 JSON 文件里的请求体（逐字照发，忽略 --variants/--question/--max-tokens）")
    ap.add_argument("--question", default=QUESTION, help="测试用问题")
    ap.add_argument("--max-tokens", type=int, default=512)
    ap.add_argument("--timeout", type=int, default=120)
    ap.add_argument("--out", default="", help="结果 JSON 落盘路径（默认 _tasks/<渠道>_thinking_switch/results.json）")
    ap.add_argument("--list", action="store_true", help="列出可用变体")
    ap.add_argument("--dry-run", action="store_true", help="只打印请求体，不发请求")
    a = ap.parse_args(argv)

    if a.list:
        for name, extra in VARIANTS.items():
            print("%-26s %s" % (name, json.dumps(extra, ensure_ascii=False) if extra else "(不注入任何字段)"))
        return 0

    if not a.channel or not a.model:
        ap.error("--channel 与 --model 必填")
    if a.body_file:
        bf = Path(a.body_file)
        if not bf.is_absolute() and not bf.exists():
            bf = ROOT / bf
        if not bf.exists():
            print("ERROR 找不到请求体文件 %s" % bf, file=sys.stderr)
            return 2
        fixed = json.loads(bf.read_text(encoding="utf-8"))
        names = ["body_file"]
        bodies = {"body_file": fixed}
    else:
        names = [v.strip() for v in a.variants.split(",") if v.strip()]
        bad = [v for v in names if v not in VARIANTS]
        if bad:
            print("ERROR 未知变体：%s（可用：%s）" % (",".join(bad), ",".join(VARIANTS)), file=sys.stderr)
            return 2
        bodies = {n: build_body(a.model, VARIANTS[n], a.question, a.max_tokens) for n in names}

    base = (a.base or site_creds.base_url(a.site)).rstrip("/")
    url = base + "/v1/chat/completions"
    print("site=%s  url=%s  channel=%s  model=%s  variants=%d"
          % (a.site, base, a.channel, a.model, len(names)))

    if a.dry_run:
        for n in names:
            print("%-26s %s" % (n, json.dumps(bodies[n], ensure_ascii=False)))
        print("(dry-run，未发请求)")
        return 0

    key = pinned_key(a.site, a.channel)
    rows = []
    print("%-26s %-5s %-6s %-9s %-8s %-8s %s"
          % ("variant", "HTTP", "ms", "think_len", "reason_tok", "text_len", "verdict / error"))
    for name in names:
        body = bodies[name]
        status, raw, ms = post(url, key, body, a.timeout)
        rec = analyze(status, raw, ms, name)
        rec["request"] = body
        rows.append(rec)
        verdict = ("OFF-OK" if rec.get("thinking_off_ok") else
                   ("STILL-ON" if rec.get("thinking_off_ok") is False else "-"))
        print("%-26s %-5s %-6s %-9s %-8s %-8s %s"
              % (name, status, ms, rec.get("thinking_chars", "-"),
                 rec.get("reasoning_tokens", "-"), rec.get("content_chars", "-"),
                 (rec.get("error") or verdict)[:80]))

    out = Path(a.out) if a.out else ROOT / "_tasks" / ("%s_thinking_switch" % a.channel) / "results.json"
    if not out.is_absolute():
        out = ROOT / out
    out.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "meta": {
            "probe": "thinking_switch",
            "site": a.site,
            "url": url,
            "channel": a.channel,
            "model": a.model,
            "variants": names,
            "question": "" if a.body_file else a.question,
            "max_tokens": None if a.body_file else a.max_tokens,
            "body_file": str(Path(a.body_file)) if a.body_file else "",
            "requests": len(rows),
            "started_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
        },
        "rows": rows,
    }
    out.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    print("results -> %s" % out)

    ok = [r for r in rows if r.get("thinking_off_ok") is True]
    print("summary: %d/%d 变体真关掉了思考%s"
          % (len(ok), len(rows), ("（%s）" % ",".join(r["variant"] for r in ok)) if ok else ""))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
