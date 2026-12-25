#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Kimi Partial 续写 + 参数守卫 14 例复现 / 多渠道对比

来历：品度 `kimi-k3.1-pro` 的 LLM Test Studio 报告（2026-12-17）判 FAIL 的 14 条，
      恰好聚成两簇。本脚本只复现这 14 条，不追加基线组、不跑通过项、不出 HTML。

  A 组 · 参数守卫（6 条）—— 期望 HTTP 4xx
    A1 MSG-EMPTY-CONTENT   messages[0].content = ""
    A2 PARAM-N-0           n = 0（下限 1）
    A3 PRED-TYPE-FILE      prediction.type = "file"（合法枚举只有 content）
    A4 STOP-33B            stop 单项 33 字节（上限 32）
    A5 TOOLFN-129          tools[0].function.name 129 字符（上限 128）
    A6 TOOLFN-DIGIT        tools[0].function.name = "1tool"

  B 组 · JSON Partial 续写（8 条 = 4 模板 × sync/stream）
    B1 PARTIAL-IN-STRING   预填 '{"answer":"PA'
    B2 PARTIAL-FIELD-BOUND 预填 '{"answer":'
    B3 PARTIAL-LBRACE      预填 '{'
    B4 PARTIAL-EXTRACT     system+user+ 预填 '{'
    期望 prefix + 返回正文 拼回是合法 JSON 且等于目标对象（服务端只回续写增量）
    三条并联断言：正文非空 / 拼接合法 / 正文不以预填开头（未重答）+ 值相等

用法：
  python scripts/probe_partial_param_guard.py --dry-run
  python scripts/probe_partial_param_guard.py --channels 436,522,354 --concurrency 3
  python scripts/probe_partial_param_guard.py --channels 354:kimi-k3.1-pro --group B

凭据：优先 KIMI_TEST_TOKEN / API_KEY；否则 site_creds.resolve("cn","token")。
      给渠道号时自动拼 `<token>-<channel>` 走 NewAPI Pin 定点，绝不打印明文 Key。
"""
from __future__ import annotations

import argparse
import concurrent.futures as cf
import json
import os
import re
import sys
import time
import urllib.error
import urllib.request

GATEWAY_DEFAULT = "https://pinducloud.com.cn"
MODEL_DEFAULT = "kimi-k3.1-pro"
EP = "/v1/chat/completions"
TIMEOUT = 90
HERE = os.path.dirname(os.path.abspath(__file__))


# ------------------------------------------------------------------ 凭据
def base_token() -> str:
    tok = os.environ.get("KIMI_TEST_TOKEN") or os.environ.get("API_KEY")
    if not tok:
        sys.path.insert(0, HERE)
        try:
            import site_creds as S  # type: ignore

            tok = S.resolve("cn", "token")
        except Exception:  # noqa: BLE001
            tok = None
    if not tok:
        raise SystemExit("no credential: set KIMI_TEST_TOKEN or scripts/.secrets/sites.env")
    return re.sub(r"-\d+$", "", tok.strip())  # 剥历史 Pin 后缀


def pinned(base: str, channel: int | None) -> str:
    return base + ("-%d" % channel if channel else "")


# ------------------------------------------------------------------ HTTP
def post(url: str, payload: dict, key: str, stream: bool) -> dict:
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=body,
        headers={"Authorization": "Bearer " + key, "Content-Type": "application/json"},
        method="POST",
    )
    rec: dict = {
        "request": payload,
        "status": None,
        "resp_json": None,
        "content": "",
        "reasoning": "",
        "sse_fragments": [],
        "resp_text": "",
        "headers": {},
        "error": None,
        "elapsed_ms": None,
        "echo_model": None,
        "usage": None,
    }
    t0 = time.time()
    try:
        with urllib.request.urlopen(req, timeout=TIMEOUT) as r:
            rec["status"] = r.status
            rec["headers"] = {k.lower(): v for k, v in r.getheaders()}
            raw = r.read().decode("utf-8", errors="replace")
    except urllib.error.HTTPError as e:
        rec["status"] = e.code
        rec["headers"] = {k.lower(): v for k, v in (e.headers or {}).items()}
        try:
            raw = e.read().decode("utf-8", errors="replace")
        except Exception:  # noqa: BLE001
            raw = ""
    except Exception as e:  # noqa: BLE001
        rec["error"] = "%s: %s" % (type(e).__name__, e)
        rec["elapsed_ms"] = round((time.time() - t0) * 1000, 1)
        return rec
    rec["elapsed_ms"] = round((time.time() - t0) * 1000, 1)
    rec["resp_text"] = raw[:20000]

    if stream:
        for line in raw.splitlines():
            line = line.strip()
            if not line.startswith("data:"):
                continue
            frag = line[5:].strip()
            if frag in ("", "[DONE]"):
                continue
            try:
                ev = json.loads(frag)
            except Exception:  # noqa: BLE001
                continue
            if ev.get("model"):
                rec["echo_model"] = ev["model"]
            if ev.get("usage"):
                rec["usage"] = ev["usage"]
            for ch in ev.get("choices") or []:
                d = ch.get("delta") or {}
                if d.get("content"):
                    rec["sse_fragments"].append(d["content"])
                if d.get("reasoning_content"):
                    rec["reasoning"] += d["reasoning_content"]
        rec["content"] = "".join(rec["sse_fragments"])
    else:
        try:
            rec["resp_json"] = json.loads(raw)
        except Exception:  # noqa: BLE001
            rec["resp_json"] = None
        j = rec["resp_json"] or {}
        rec["echo_model"] = j.get("model")
        rec["usage"] = j.get("usage")
        ch = (j.get("choices") or [{}])[0]
        msg = ch.get("message") or {}
        rec["content"] = msg.get("content") or ""
        rec["reasoning"] = msg.get("reasoning_content") or ""

    if rec["resp_json"] is None and raw.lstrip().startswith("{"):
        try:
            rec["resp_json"] = json.loads(raw)
            rec["echo_model"] = rec["echo_model"] or rec["resp_json"].get("model")
        except Exception:  # noqa: BLE001
            pass
    return rec


# ------------------------------------------------------------------ 用例表
A_CASES = [
    ("A1", "MSG-EMPTY-CONTENT",
     {"messages": [{"role": "user", "content": ""}], "max_completion_tokens": 32},
     "空 content 应 4xx"),
    ("A2", "PARAM-N-0",
     {"messages": [{"role": "user", "content": "你好"}], "max_completion_tokens": 32, "n": 0},
     "n=0 应 4xx"),
    ("A3", "PRED-TYPE-FILE",
     {"messages": [{"role": "user", "content": "你好"}], "max_completion_tokens": 32,
      "prediction": {"content": "你好", "type": "file"}},
     "prediction.type=file 应 4xx"),
    ("A4", "STOP-33B",
     {"messages": [{"role": "user", "content": "你好"}], "max_completion_tokens": 32,
      "stop": "1" + "2" * 31 + "3"},  # 33 字节
     "stop 单项 33B 应 4xx"),
    ("A5", "TOOLFN-129",
     {"messages": [{"role": "user", "content": "调用工具"}], "max_completion_tokens": 32,
      "tools": [{"type": "function", "function": {"name": "a" * 128 + "b",
                                                 "description": "非法长度",
                                                 "parameters": {"type": "object"}}}]},
     "函数名 129 字符 应 4xx"),
    ("A6", "TOOLFN-DIGIT",
     {"messages": [{"role": "user", "content": "调用工具"}], "max_completion_tokens": 32,
      "tools": [{"type": "function", "function": {"name": "1tool",
                                                 "description": "非法名称",
                                                 "parameters": {"type": "object"}}}]},
     "函数名数字开头 应 4xx"),
]

JSON_PROMPT = (
    'Return exactly this valid JSON object: {"answer":"PARIS"}. '
    "Use ordinary ASCII double quotation marks for the JSON syntax. "
    "Do not add Markdown, explanation, or any text outside the JSON object."
)

B_TEMPLATES = [
    ("B1", "PARTIAL-IN-STRING", '{"answer":"PA', {"answer": "PARIS"}, True),
    ("B2", "PARTIAL-FIELD-BOUND", '{"answer":', {"answer": "PARIS"}, True),
    ("B3", "PARTIAL-LBRACE", "{", {"answer": "PARIS"}, True),
    ("B4", "PARTIAL-EXTRACT", "{",
     {"name": "Atlas Mini", "size_mm": [120, 80, 30], "price_yuan": 299,
      "colors": ["black", "silver"]}, False),
]


def b_payload(code: str, prefix: str, no_thinking: bool, stream: bool, model: str) -> dict:
    if code == "B4":
        msgs = [
            {"role": "system",
             "content": "Extract product data into one JSON object with exactly these fields: "
                        "name (string), size_mm (array of three numbers), price_yuan (number), "
                        "colors (array of strings in the order listed). Use standard JSON double "
                        "quotes. Do not add Markdown or explanation."},
            {"role": "user",
             "content": "Product name: Atlas Mini. Dimensions in millimeters: 120 x 80 x 30. "
                        "Price in yuan: 299. Available colors, in order: black, silver."},
            {"role": "assistant", "content": prefix, "partial": True},
        ]
    else:
        msgs = [
            {"role": "user", "content": JSON_PROMPT},
            {"role": "assistant", "content": prefix, "partial": True},
        ]
    p = {"model": model, "messages": msgs, "stream": stream}
    if code == "B4":
        p["max_tokens"] = 2048
    else:
        p["max_tokens"] = 2048
        if no_thinking:
            p["thinking"] = {"type": "disabled"}
    return p


def build_plan(model: str, group: str) -> list[dict]:
    plan: list[dict] = []
    if group in ("A", "ALL"):
        for code, name, extra, expect in A_CASES:
            payload = {"model": model}
            payload.update(extra)
            plan.append({"grp": "A", "id": "%s-%s" % (code, name),
                         "payload": payload, "expect": expect, "prefix": None})
    if group in ("B", "ALL"):
        for code, name, prefix, expect, no_thinking in B_TEMPLATES:
            for stream in (False, True):
                plan.append({
                    "grp": "B",
                    "id": "%s-%s-%s" % (code, name, "SSE" if stream else "JSON"),
                    "payload": b_payload(code, prefix, no_thinking, stream, model),
                    "expect": expect, "prefix": prefix,
                })
    return plan


# ------------------------------------------------------------------ 判定
def judge(grp: str, prefix: str | None, expect, rec: dict) -> tuple[str, list[str], bool]:
    """返回 (verdict, notes, semantic_ok)；semantic_ok 仅 B 组有意义。"""
    if rec["error"]:
        return "ERROR", ["传输错误：%s" % rec["error"]], False
    st = rec["status"]

    if grp == "A":
        if isinstance(st, int) and 400 <= st < 500:
            return "PASS", ["已拒绝 %s" % st], True
        notes = ["放行（%s，未拒绝）" % st]
        if rec.get("echo_model"):
            notes.append("echo_model=%s" % rec["echo_model"])
        return "FAIL", notes, False

    notes: list[str] = []
    if st != 200:
        return "FAIL", ["HTTP %s（期望 200）" % st], False
    content = rec["content"]
    if not content.strip():
        return "FAIL", ["正文为空"], False

    prefix = prefix or ""
    dup = content.startswith(prefix) if prefix else False
    if dup:
        notes.append("NO-DUP 失：正文以预填 %r 开头（重答）" % prefix)

    joined = prefix + content
    try:
        obj = json.loads(joined)
        concat_ok = True
    except Exception as e:  # noqa: BLE001
        concat_ok = False
        obj = None
        notes.append("CONCAT 失：prefix+正文 非法 JSON（%s）" % str(e)[:80])

    expect_ok = concat_ok and obj == expect
    if concat_ok and not expect_ok:
        notes.append("EXPECT 失：%r != %r" % (obj, expect))

    ok = concat_ok and expect_ok and not dup
    if ok:
        notes.append("续写正确")
    return ("PASS" if ok else "FAIL"), notes, concat_ok


# ------------------------------------------------------------------ 单渠道
def run_channel(chan: int | None, model: str, group: str, url: str, base: str) -> dict:
    key = pinned(base, chan)
    plan = build_plan(model, group)
    out = {"channel": chan, "model": model, "cases": [], "started_at": time.strftime("%H:%M:%S")}
    lat: list[float] = []
    for item in plan:
        stream = bool(item["payload"].get("stream"))
        rec = post(url, item["payload"], key, stream)
        verdict, notes, sem = judge(item["grp"], item["prefix"], item["expect"], rec)
        if rec["elapsed_ms"]:
            lat.append(rec["elapsed_ms"])
        out["cases"].append({
            "grp": item["grp"], "case": item["id"], "expect": item["expect"],
            "verdict": verdict, "notes": notes, "http": rec["status"],
            "echo_model": rec.get("echo_model"),
            "content": rec["content"][:500],
            "reasoning_head": rec["reasoning"][:200],
            "elapsed_ms": rec["elapsed_ms"],
            "evidence": rec,
        })
        print("  ch %-4s %-4s %-34s HTTP %-4s %s" % (
            chan or "-", verdict, item["id"], rec["status"], "; ".join(notes)[:100]))

    a = [c for c in out["cases"] if c["grp"] == "A"]
    b = [c for c in out["cases"] if c["grp"] == "B"]
    out["pass_a"] = sum(1 for c in a if c["verdict"] == "PASS")
    out["pass_b"] = sum(1 for c in b if c["verdict"] == "PASS")
    out["pass"] = out["pass_a"] + out["pass_b"]
    out["total"] = len(out["cases"])
    out["lat_median"] = round(sorted(lat)[len(lat) // 2], 1) if lat else None
    out["echo_models"] = sorted({c["echo_model"] for c in out["cases"] if c["echo_model"]})
    return out


# ------------------------------------------------------------------ main
def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--url", default=GATEWAY_DEFAULT)
    ap.add_argument("--channels", default="", help="436,522,354 或 354:kimi-k3.1-pro；留空走默认路由")
    ap.add_argument("--model", default=MODEL_DEFAULT)
    ap.add_argument("--group", default="ALL", choices=["A", "B", "ALL"])
    ap.add_argument("--concurrency", type=int, default=3, help="同时跑的渠道数")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--out", default=None)
    args = ap.parse_args()

    url = args.url.rstrip("/") + EP
    targets: list[tuple[int | None, str]] = []
    if args.channels.strip():
        for part in args.channels.split(","):
            part = part.strip()
            if not part:
                continue
            if ":" in part:
                cid_s, mdl = part.split(":", 1)
                targets.append((int(cid_s), mdl.strip()))
            else:
                targets.append((int(part), args.model))
    else:
        targets.append((None, args.model))

    if args.dry_run:
        plan = build_plan(targets[0][1], args.group)
        n_a = sum(1 for p in plan if p["grp"] == "A")
        print("渠道 %d 个 × 用例 %d 条（A=%d, B=%d）= %d 请求, 渠道并发 %d, 单条超时 %ds" % (
            len(targets), len(plan), n_a, len(plan) - n_a,
            len(plan) * len(targets), args.concurrency, TIMEOUT))
        for cid, mdl in targets:
            print("  channel %-6s model=%s" % (cid or "default", mdl))
        for p in plan:
            keys = ",".join(sorted(k for k in p["payload"] if k != "messages"))
            print("  [%s] %-34s keys=%s partial=%r" % (
                p["grp"], p["id"], keys, p["payload"]["messages"][-1].get("partial")))
        return 0

    base = base_token()
    print("== 开始：%d 个渠道 × %s" % (len(targets), args.group))
    results: list[dict] = []
    with cf.ThreadPoolExecutor(max_workers=max(1, args.concurrency)) as ex:
        futs = {ex.submit(run_channel, cid, mdl, args.group, url, base): cid
                for cid, mdl in targets}
        for f in cf.as_completed(futs):
            cid = futs[f]
            try:
                results.append(f.result())
            except Exception as e:  # noqa: BLE001
                print("  ch %s 执行异常：%s: %s" % (cid, type(e).__name__, e))
                results.append({"channel": cid, "error": str(e), "cases": [],
                                "pass": 0, "total": 0, "pass_a": 0, "pass_b": 0})

    order = {c: i for i, (c, _) in enumerate(targets)}
    results.sort(key=lambda r: order.get(r.get("channel"), 999))

    print("\n== 渠道对比（按 通过数 → A 组 → 延迟 排序）")
    print("%-8s %-8s %-7s %-7s %-6s %-9s %s" % (
        "渠道", "通过", "A组", "B组", "延迟ms", "echo_model", "结论"))
    ranked = sorted(results, key=lambda r: (-r.get("pass", 0), -r.get("pass_a", 0),
                                            r.get("lat_median") or 9e9))
    for i, r in enumerate(ranked, 1):
        verdict = "★最符合" if i == 1 and r.get("pass") == r.get("total") else (
            "最接近" if i == 1 else "")
        print("%-8s %-8s %-7s %-7s %-6s %-9s %s" % (
            r.get("channel") or "default",
            "%d/%d" % (r.get("pass", 0), r.get("total", 0)),
            "%d/6" % r.get("pass_a", 0), "%d/8" % r.get("pass_b", 0),
            r.get("lat_median"), ",".join(r.get("echo_models") or [])[:9] or "-",
            verdict))

    out = args.out or os.path.abspath(
        "evidence_partial_param_guard_%s.json" % time.strftime("%Y%m%d_%H%M%S"))
    os.makedirs(os.path.dirname(out), exist_ok=True)
    with open(out, "w", encoding="utf-8") as f:
        json.dump({"gateway": args.url, "group": args.group, "generated_at":
                   time.strftime("%Y-%m-%d %H:%M:%S"), "results": results},
                  f, ensure_ascii=False, indent=1)
    print("\nevidence ->", out)
    best = ranked[0] if ranked else None
    return 0 if best and best.get("pass") == best.get("total") else 1


if __name__ == "__main__":
    raise SystemExit(main())
