"""把模块 01 / 02 的回执转成 model-test-report 技能吃的 `results[]` 会话格式，
再用官方 `build_report.py` 出「金总测试脚本」同款单文件报告。

用法：
    python ci/to_model_report_json.py --m01 reports/2026-12/166_m01_thinking_result.json \
        --m02 temp/_m02_mock.json -o temp/modules_0102_report_input.json
    python _work/model-test-report/model-test-report/scripts/build_report.py \
        --results temp/modules_0102_report_input.json -o reports/2026-12/166_模块01+02_模型测试报告.html \
        --title "金总测试脚本 · 渠道 166 · 模块 01+02"
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path

PATH = {"chat": "/v1/chat/completions", "messages": "/v1/messages",
        "responses": "/v1/responses"}
PROTO_ZH = {"chat": "Chat", "messages": "Messages", "responses": "Responses"}
MARK = {"PASS": "✓", "FAIL": "✗", "RECORD": "·", "ERROR": "!", "SKIP": "-"}


def load(p: str) -> dict:
    return json.loads(Path(p).read_text(encoding="utf-8"))


def ok_of(verdict: str):
    return {"PASS": True, "FAIL": False}.get(verdict)   # RECORD/ERROR → None（未判定）


def http_entry(proto: str, label: str, status: int, ms: int, params: dict,
               resp: dict) -> dict:
    return {
        "method": "POST",
        "url": PATH.get(proto, "/v1/chat/completions"),
        "status": status,
        "req_body": json.dumps(params, ensure_ascii=False),
        "resp_body": json.dumps(resp, ensure_ascii=False),
        "note": f"{label} · {ms} ms" if ms else label,
    }


def m01_cases(data: dict, spec: dict) -> list[dict]:
    by_id = {c["id"]: c for c in spec.get("cases") or []}
    out = []
    for c in data.get("cases") or []:
        s = by_id.get(c["id"]) or {}
        params = s.get("patch") or {}
        lines, https = [], []
        for mode, label in (("ns", "非流式"), ("s", "流式")):
            m = (c.get("modes") or {}).get(mode)
            if not m:
                continue
            v = m.get("verdict") or "RECORD"
            d = str(m.get("detail") or "").replace("\n", " ")
            if d.startswith(label):                 # 脚本的 detail 已带「非流式/流式」
                d = d[len(label):].lstrip(" ·")
            lines.append(f"{MARK.get(v, '·')} {label} 期望 200 实得 {d}")
            o = m.get("obs") or {}
            p = dict(params)
            if mode == "s":
                p["stream"] = True
            https.append(http_entry(c["proto"], label, o.get("status") or 0,
                                    o.get("ms") or 0, p,
                                    {k: o.get(k) for k in
                                     ("status", "think_chars", "text_len", "tok",
                                      "reasoning_effort", "tools") if o.get(k) is not None}))
        out.append({
            "no": c["id"], "cat": PROTO_ZH.get(c["proto"], c["proto"]),
            "name": c.get("title") or "", "pri": c.get("level") or "",
            "ok": ok_of(c.get("verdict")), "dur_ms": int((c.get("seconds") or 0) * 1000),
            "detail": "\n".join(lines) + f"\n判据 {c.get('rule')}",
            "http": https,
            "extra": {"text": f"判定：{c.get('verdict')}｜{c.get('verdict_detail') or ''}"},
        })
    return out


def m02_cases(data: dict, spec: dict) -> list[dict]:
    by_id = {c["id"]: c for c in spec.get("cases") or []}
    out = []
    for c in data.get("cases") or []:
        s = by_id.get(c["id"]) or {}
        base = dict(s.get("patch") or {})
        if s.get("prefix_tokens"):
            base["prefix_tokens"] = s["prefix_tokens"]
        lines, https = [], []
        for o in c.get("obs") or []:
            if o.get("status") is None:
                continue
            n = o.get("n") or 1
            if n > 1:
                lines.append(f"{MARK.get(c.get('verdict'), '·')} {o.get('label')} "
                             f"{n} 路并发 → 写 {o.get('writeN')} 份 / 读 {o.get('readN')} 路")
                https.append(http_entry(c["proto"], f"{o.get('label')} ×{n}",
                                        o.get("status") or 0, o.get("ms") or 0, base,
                                        {"lanes": n, "write_lanes": o.get("writeN"),
                                         "read_lanes": o.get("readN")}))
                continue
            lines.append(f"{MARK.get(c.get('verdict'), '·')} {o.get('label')} 期望 200 "
                         f"实得 status={o.get('status')} cached={o.get('cached')} "
                         f"writ={o.get('writ')}")
            https.append(http_entry(c["proto"], o.get("label"), o.get("status") or 0,
                                    o.get("ms") or 0, base,
                                    {k: o.get(k) for k in
                                     ("status", "cached", "writ", "w5m", "w1h", "tok")
                                     if o.get(k) is not None}))
        out.append({
            "no": c["id"], "cat": PROTO_ZH.get(c["proto"], c["proto"]),
            "name": c.get("title") or "", "pri": c.get("level") or "",
            "ok": ok_of(c.get("verdict")), "dur_ms": int((c.get("seconds") or 0) * 1000),
            "detail": "\n".join(lines) + f"\n判据 {c.get('rule')}｜{(c.get('detail') or '').split('｜')[0]}",
            "http": https,
            "extra": {"text": f"判定：{c.get('verdict')}｜{c.get('detail') or ''}"},
        })
    return out


def main() -> int:
    ap = argparse.ArgumentParser(description="模块 01/02 回执 → model-test-report 会话 JSON")
    ap.add_argument("--m01", required=True)
    ap.add_argument("--m02", required=True)
    ap.add_argument("--m01-spec", default="ci/cases/m01_thinking.json")
    ap.add_argument("--m02-spec", default="ci/cases/m02_cache.json")
    ap.add_argument("-o", "--out", required=True)
    ap.add_argument("--title", default="")
    args = ap.parse_args()

    d1, d2 = load(args.m01), load(args.m02)
    cases = (m01_cases(d1, load(args.m01_spec))
             + m02_cases(d2, load(args.m02_spec)))
    obj = {
        "title": args.title or f"渠道 166 · {d1.get('model')} · 模块 01+02 接入验收",
        "endpoint": d1.get("base") or d2.get("base") or "",
        "model": d1.get("model") or d2.get("model") or "",
        "model_scope": "第三方接入（NewAPI 网关）",
        "cases_file": "ci/cases/m01_thinking.json + ci/cases/m02_cache.json",
        "timestamp": f"{d1.get('started') or d2.get('started') or ''}",
        "results": cases,
    }
    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(obj, ensure_ascii=False, indent=1), encoding="utf-8")
    n_http = sum(len(c["http"]) for c in cases)
    print(f"{out}  用例 {len(cases)}（{sum(1 for c in cases if c['no'].startswith('M01'))}"
          f"+{sum(1 for c in cases if c['no'].startswith('M02'))}）HTTP 记录 {n_http}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())


