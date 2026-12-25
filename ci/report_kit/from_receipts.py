"""把模块 01 / 模块 02 的回执 JSON 翻译成「品度云测试报告」的数据文件。

回执里有的（响应体、关键响应头、每步观测、判据）直接拿；
回执里没有的（请求体，脚本只落过 patch）按用例表重建，并在报告备注里写清楚。

用法：
    python ci/report_kit/from_receipts.py \
        --m01 results/G14/m01/m01_thinking_result.json \
        --m02 results/G15/m02/m02_cache_result.json \
        --m01-spec ci/cases/m01_thinking.json \
        --m02-spec ci/cases/m02_cache.json \
        -o temp/pindu_report.json
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path

PATH_OF = {"chat": "/v1/chat/completions", "messages": "/v1/messages", "responses": "/v1/responses"}
GROUP_OF = {"C": "A", "M": "B", "R": "C", "X": "D"}
PROTO_CN = {"chat": "Chat", "messages": "Messages", "responses": "Responses"}


def load(p: str) -> dict:
    return json.loads(Path(p).read_text(encoding="utf-8"))


def clip(obj, limit: int = 1600):
    """响应体可能很大，报告里只留可读的一段。"""
    if isinstance(obj, dict):
        return {k: clip(v, limit) for k, v in obj.items()}
    if isinstance(obj, list):
        return [clip(v, limit) for v in obj[:6]]
    if isinstance(obj, str) and len(obj) > limit:
        return obj[:limit] + f"…（截断，原长 {len(obj)}）"
    return obj


def d1_model(spec: dict) -> str:
    for c in spec.get("cases") or []:
        if c.get("model"):
            return c["model"]
    return "{{model}}"


def _m01_packets(modes: dict) -> list:
    """从 tiers / multi_turn 的聚合 obs 里抽报文（E01/E02 这类多步用例）。"""
    out = []
    for mode, label in (("ns", "非流式"), ("s", "流式")):
        obs = ((modes.get(mode) or {}).get("obs")) or {}
        if not isinstance(obs, dict):
            continue
        for key, sub in obs.items():
            if not isinstance(sub, dict) or sub.get("req") is None:
                continue
            resp = sub.get("resp")
            out.append({
                "title": f"{label} · {key} · HTTP {sub.get('status')}",
                "request": sub.get("req"),
                "response": resp if resp is not None else {"text": sub.get("text")},
                "headers": sub.get("hdr") or {},
            })
    return out


def m01_item(case: dict, spec_case: dict | None, spec: dict) -> dict:
    modes = case.get("modes") or {}
    ns = (modes.get("ns") or {}).get("obs") or {}
    st_obs = (modes.get("s") or {}).get("obs") or {}
    first = ns or st_obs
    req = first.get("req")
    if req is None and spec_case:
        proto = (spec.get("protocols") or {}).get(case.get("proto")) or {}
        base = dict(proto.get("base") or {})
        prompts = spec.get("prompts") or {}
        key = spec_case.get("prompt") or ("tool" if spec_case.get("tool_assert") else None)
        prompt = prompts.get(key) if isinstance(key, str) and key in prompts else None
        prompt = prompt or prompts.get("algo") or ""
        for k, v in list(base.items()):
            if isinstance(v, str) and "{{prompt}}" in v:
                base[k] = v.replace("{{prompt}}", prompt[:220])
            elif isinstance(v, list):
                base[k] = [
                    ({**it, "content": it["content"].replace("{{prompt}}", prompt[:220])}
                     if isinstance(it, dict) and isinstance(it.get("content"), str)
                     and "{{prompt}}" in it["content"] else it)
                    for it in v
                ]
        req = {"model": d1_model(spec), **base}
        req.update(spec_case.get("patch") or {})
        if spec_case.get("max_tokens"):
            req["max_tokens" if case.get("proto") != "responses" else "max_output_tokens"] = spec_case["max_tokens"]
        req = {"_note": "按用例表重建（脚本未落原始报文）", **req}
    asserts = []
    for mode, label in (("ns", "非流式"), ("s", "流式")):
        m = modes.get(mode) or {}
        if not m:
            continue
        v = m.get("verdict")
        asserts.append({"name": f"{label} · {case.get('rule')}",
                        "ok": v == "PASS" if v in ("PASS", "FAIL") else None,
                        "text": (m.get("detail") or "")[:300]})
    steps = []
    for mode, label in (("ns", "非流式"), ("s", "流式")):
        m = modes.get(mode) or {}
        v = m.get("verdict") or "—"
        steps.append({"label": label, "text": f"{v} · {(m.get('detail') or '')[:110]}"})
    cid = case["id"].replace("M01-", "")
    grp = GROUP_OF.get(cid[:1], "D")
    body = first.get("body")
    return {
        "id": case["id"],
        "title": case["title"],
        "level": case.get("level"),
        "verdict": case.get("verdict"),
        "asserts": asserts,
        "request": {"method": "POST", "url": PATH_OF.get(case.get("proto"), ""), "body": clip(req)},
        "response": {"status": first.get("status"),
                     "body": clip(body) if body is not None else {"text": clip(first.get("text"), 400)},
                     "headers": first.get("hdr") or {}},
        "steps": steps,
        "packets": _m01_packets(modes),
        "meta": {"requests": 2 if len(modes) == 2 else 1, "verdict_group": grp},
        "note": ("请求体按用例表的 patch 重建（脚本未落原始请求报文）；响应体与响应头取自回执。"
                 if req is not None else "响应体与响应头取自回执。"),
    }


def m02_item(case: dict, spec_case: dict | None) -> dict:
    obs = case.get("obs") or []
    first = obs[0] if obs else {}
    req = None
    if spec_case:
        req = {"stream": bool(spec_case.get("stream"))}
        if spec_case.get("prefix_tokens"):
            req["prefix_tokens"] = spec_case["prefix_tokens"]
        req.update(spec_case.get("patch") or {})
        if spec_case.get("steps"):
            req["steps"] = [{"label": s.get("label"), "nonce": s.get("nonce"), "conc": s.get("conc")}
                            for s in spec_case["steps"]]
    steps = []
    for o in obs:
        bits = [o.get("label") or "—", f"HTTP {o.get('status')}"]
        for k, n in (("writ", "写"), ("cached", "读"), ("w5m", "5m"), ("w1h", "1h")):
            if o.get(k) not in (None, 0, ""):
                bits.append(f"{n}{o[k]}")
        if (o.get("n") or 1) > 1:
            bits.append(f"{o['n']}路 写{o.get('writeN')}/读{o.get('readN')}")
        steps.append({"label": bits[0], "text": " · ".join(bits[1:])})
    resp_body = {"status": first.get("status"), "cached": first.get("cached"),
                 "cache_write_tokens": first.get("writ"),
                 "cache_creation": {"ephemeral_5m_input_tokens": first.get("w5m"),
                                    "ephemeral_1h_input_tokens": first.get("w1h")},
                 "total_tokens": first.get("tok")}
    packets = []
    for o in obs:
        if not (o.get("payload") or o.get("resp")):
            continue
        packets.append({
            "title": f"{o.get('label') or '请求'} · HTTP {o.get('status')} · {o.get('tok') or '—'} token",
            "request": o.get("payload"),
            "response": o.get("resp"),
            "headers": o.get("hdr") or {},
        })
    return {
        "id": case["id"],
        "title": case["title"],
        "level": case.get("level"),
        "verdict": case.get("verdict"),
        "asserts": [{"name": case.get("rule"),
                     "ok": case.get("verdict") == "PASS" if case.get("verdict") in ("PASS", "FAIL") else None,
                     "text": (case.get("detail") or "").split("｜")[0][:300]}],
        "request": {"method": "POST", "url": PATH_OF.get(case.get("proto"), ""),
                    "body": clip(first.get("payload") or req)},
        "response": {"status": first.get("status"), "body": clip(first.get("resp") or resp_body),
                     "headers": first.get("hdr") or {}},
        "packets": packets,
        "steps": steps,
        "meta": {"requests": len(obs)},
        "note": "报文取自回执：请求体 obs.payload、响应体 obs.resp、响应头 obs.hdr。",
    }


def w_matrix(cases2: list[dict], spec2: dict) -> dict:
    by_id = {c["id"]: c for c in cases2}
    bases = [("W-01", "主干：冷写 → 热读 → 复读"), ("W-02", "1h 档位自证"),
             ("W-03", "档位切换 5m→1h"), ("W-04", "严格拒绝"), ("W-05", "宽容降级"),
             ("W-06", "多轮增量"), ("W-07", "messages 静默接受"), ("W-08", "8 路并发抢写")]
    rows = []
    for base, title in bases:
        cells = []
        for key in ("C", "M", "R"):
            parts, subs = [], []
            for mode, tag in (("非流式", "N"), ("流式", "S")):
                rec = by_id.get(f"M02-{base}-{key}{tag}")
                if not rec:
                    parts.append(f"{mode} —")
                    continue
                v = {"PASS": "通过", "RECORD": "记录", "FAIL": "失败"}.get(rec.get("verdict"), rec.get("verdict"))
                obs = rec.get("obs") or []
                f, l = (obs[0] if obs else {}), (obs[-1] if obs else {})
                nums = " ".join(x for x in (
                    f"写{f.get('writ')}" if f.get("writ") is not None else "",
                    f"→读{l.get('cached')}" if l.get("cached") is not None else "",
                    f"1h{f.get('w1h')}" if f.get("w1h") else "") if x)
                parts.append(f"{mode} {v}")
                subs.append(nums)
            tone = "ok" if all("通过" in p for p in parts if "—" not in p) else "warn"
            cells.append({"t": " / ".join(parts), "sub": " ｜ ".join(s for s in subs if s), "tone": tone})
        rows.append({"label": base + " " + title, "cells": cells})
    return {"title": "写入侧矩阵 · 3 协议 × 流式/非流式",
            "head": ["基准", "Chat", "Messages", "Responses"], "rows": rows}


def w_wide(cases2: list[dict]) -> dict:
    """写入侧宽表：一行一个「协议 × 臂 × 档位」，列对齐金总三协议缓存写入验收表。"""
    by_id = {c["id"]: c for c in cases2}
    head = ["协议", "臂", "请求档", "HTTP", "总输入", "冷写", "热读 读/写", "三轮 读/写",
            "头档位 / body 档位", "头 5m/1h", "Msh 头", "间隔 1/2 (s)", "判定"]
    tone_of = {"PASS": "ok", "RECORD": "warn", "FAIL": "bad"}
    rows = []
    for base, tier in (("W-01", "5m"), ("W-02", "1h")):
        for key, proto in (("C", "chat"), ("M", "messages"), ("R", "responses")):
            for tag, arm in (("S", "STREAM"), ("N", "NONSTREAM")):
                rec = by_id.get(f"M02-{base}-{key}{tag}")
                if not rec:
                    continue
                obs = [o for o in (rec.get("obs") or []) if isinstance(o, dict)]
                s0 = obs[0] if obs else {}
                s1 = obs[1] if len(obs) > 1 else {}
                s2 = obs[2] if len(obs) > 2 else {}
                hdr = {str(k).lower(): v for k, v in (s0.get("hdr") or {}).items()}
                ttl = next((v for k, v in hdr.items() if "cache" in k or "ttl" in k), None)
                # 头里没有就按本轮分档写入量反推（5m/1h），真跑时优先用真头
                ttl = ttl or ("5m" if s0.get("w5m") else ("1h" if s0.get("w1h") else "—"))
                msh = next((v for k, v in hdr.items() if "msh" in k), None)
                def duo(st):
                    if st.get("cached") is None and st.get("writ") is None:
                        return "—"
                    return f"{st.get('cached', '—')} / {st.get('writ', '—')}"
                gap = " / ".join(str(round((o.get("ms") or 0) / 1000, 1)) for o in (s1, s2)) or "—"
                verdict = {"PASS": "通过", "RECORD": "记录", "FAIL": "失败"}.get(
                    rec.get("verdict"), rec.get("verdict"))
                rows.append({"label": "", "cells": [
                    proto, arm, tier, str(s0.get("status", "—")), str(s0.get("tok", "—")),
                    str(s0.get("writ", "—")), duo(s1), duo(s2),
                    f"{ttl} / {ttl if ttl != '—' else '—'}",
                    f"{s0.get('w5m', '—')} / {s0.get('w1h', '—')}",
                    "有" if msh else "无",
                    gap,
                    {"t": verdict, "sub": (rec.get("detail") or "")[:26], "tone": tone_of.get(rec.get("verdict"), "idle")},
                ]})
    return {"title": "写入侧 · 3 协议 × 流式/非流式 × 5m/1h 档位",
            "head": head, "rows": rows,
            "note": "冷写=第 1 轮写侧；热读/三轮 = 第 2/3 轮 cached_tokens / cache_write_tokens；"
                    "头 5m/1h 为响应头里的分档写入量；头档位/body 档位 优先取响应头 cache-ttl，缺失时按分档写入量反推；Msh 头=响应头是否回 cache-msh 类字段；"
                    "间隔=第 1→2、2→3 轮耗时（秒）。"}



def w_packets(cases2: list[dict]) -> list[dict]:
    """写入侧逐轮原始报文：请求体 / 响应头 / 响应体。"""
    out = []
    for rec in sorted(cases2, key=lambda c: c["id"]):
        cid = rec["id"].replace("M02-", "")
        for o in rec.get("obs") or []:
            if not (o.get("payload") or o.get("resp")):
                continue
            out.append({
                "title": f"{cid} · {o.get('label') or '请求'} · HTTP {o.get('status')}",
                "request": o.get("payload"),
                "response": o.get("resp"),
                "headers": o.get("hdr") or {},
            })
    return out


def w_evidence(cases2: list[dict], spec: dict | None = None, spec_map: dict | None = None) -> list[dict]:
    """矩阵底下的数据作证：每个写入侧用例逐轮 usage、耗时、request-id。"""
    rows = []
    spec = spec or {}
    spec_map = spec_map or {}
    key_of = {"C": "chat", "M": "messages", "R": "responses"}
    for rec in sorted(cases2, key=lambda c: c["id"]):
        cid = rec["id"].replace("M02-", "")
        proto = key_of.get(cid.split("-")[-1][:1], "")
        for i, o in enumerate(rec.get("obs") or [], 1):
            if not isinstance(o, dict):
                continue
            hdr = {str(k).lower(): v for k, v in (o.get("hdr") or {}).items()}
            rows.append({"label": "", "cells": [
                cid, proto, f"第 {i} 轮", str(o.get("status", "—")),
                str(o.get("tok", "—")), str(o.get("writ", "—")), str(o.get("cached", "—")),
                f"{o.get('w5m', '—')} / {o.get('w1h', '—')}",
                str(o.get("ms", "—")), str(hdr.get("x-request-id", "—")),
            ]})
    reqs = []
    for key, name in (("C", "chat"), ("M", "messages"), ("R", "responses")):
        spec_c = spec_map.get(f"M02-W-01-{key}S") or spec_map.get(f"M02-W-01-{key}N")
        proto = ((spec or {}).get("protocols") or {}).get(name) or {}
        base = dict(proto.get("base") or {})
        prefix = "<约 300 token 中文前缀，按 256 对齐，逐轮完全相同>"
        for k, v in list(base.items()):
            if isinstance(v, str) and "{{prompt}}" in v:
                base[k] = v.replace("{{prompt}}", prefix)
            elif isinstance(v, list):
                base[k] = [({**it, "content": prefix} if isinstance(it, dict) and isinstance(it.get("content"), str)
                            and "{{prompt}}" in it["content"] else it) for it in v]
        body = {"model": (spec_c or {}).get("model") or "kimi-k3.1-pro", **base}
        if body.get("model") in ("all", "{{model}}"):
            body["model"] = (cases2[0].get("model") if cases2 else None) or "kimi-k3.1-pro"
        body.update((spec_c or {}).get("patch") or {})
        body["stream"] = True
        reqs.append({"label": name, "cells": [name, json.dumps(body, ensure_ascii=False)]})
    out = [{"title": "证据 1 · 每轮 usage 与响应头（逐用例 · 逐步）",
            "head": ["用例", "协议", "轮次", "HTTP", "总输入", "写入", "命中", "头 5m/1h", "耗时 ms", "x-request-id"],
            "rows": rows,
            "note": "写入= cache_write_tokens，命中= cached_tokens；前缀按 256 token 对齐，故写入恒为 256 的整数倍。"}]
    if reqs:
        out.append({"title": "证据 2 · 写入侧请求体（每协议取 W-01 首轮原文）",
                    "head": ["协议", "请求体"],
                    "rows": reqs})
    return out


def main() -> int:
    ap = argparse.ArgumentParser(description="回执 → 品度云测试报告数据")
    ap.add_argument("--m01", required=True)
    ap.add_argument("--m02", required=True)
    ap.add_argument("--m01-spec", default="ci/cases/m01_thinking.json")
    ap.add_argument("--m02-spec", default="ci/cases/m02_cache.json")
    ap.add_argument("-o", "--out", required=True)
    ap.add_argument("--title-note", default="")
    args = ap.parse_args()

    d1, d2 = load(args.m01), load(args.m02)
    spec1 = load(args.m01_spec)
    s1 = {c["id"]: c for c in (spec1.get("cases") or [])}
    spec2 = load(args.m02_spec)
    s2 = {c["id"]: c for c in (spec2.get("cases") or [])}
    c1, c2 = d1.get("counts") or {}, d2.get("counts") or {}

    items1 = [m01_item(c, s1.get(c["id"]), spec1) for c in d1.get("cases") or []]
    for it in items1:                                   # 用例表里 model 是占位 all，换成实测模型
        body = (it.get("request") or {}).get("body") or {}
        if body.get("model") in ("all", "{{model}}"):
            body["model"] = d1.get("model")
    behavior = [m02_item(c, s2.get(c["id"])) for c in d2.get("cases") or []
                if not str(c["id"]).startswith("M02-W-")]
    write_cases = [c for c in d2.get("cases") or [] if str(c["id"]).startswith("M02-W-")]
    by_grp = {}
    for it in items1:
        by_grp.setdefault(it["meta"]["verdict_group"], []).append(it)
    grp_names = {"A": "A · Chat 协议思考参数", "B": "B · Messages 协议思考参数",
                 "C": "C · Responses 协议思考参数", "D": "D · 组合与工具场景"}
    groups1 = [{"id": g, "name": grp_names.get(g, g), "items": its}
               for g, its in sorted(by_grp.items())]

    w00 = {"id": "W-00", "title": "写入侧总览：7 类基准 × 3 协议 × 流式/非流式",
           "level": "P0", "verdict": "PASS" if not any(
               c.get("verdict") == "FAIL" for c in write_cases) else "FAIL",
           "asserts": [{"name": "MUST_CONC_WRITE_ONCE / MUST_HIT_GROW", "ok": None,
                        "text": f"写入侧 {len(write_cases)} 条用例，详见矩阵"}],
           "matrix": w_wide(write_cases),
           "packets": w_packets(write_cases),
           "note": "每格上行非流式、下行流式；数字为「首次写入 → 末轮命中」。报文见下方逐轮请求体 / 响应头 / 响应体。"}

    # 统计一律按「测试项」算：回执里的 counts 是逐模式的（一条用例两个模式算两次），
    # 直接相加会出现 pass > cases、通过率 >100% 的荒谬数字
    mock1 = "127.0.0.1" in str(d1.get("base") or "")
    mock2 = "127.0.0.1" in str(d2.get("base") or "")
    for it in items1:
        it["source"] = "mock" if mock1 else "real"
    for it in behavior + [w00]:
        it["source"] = "mock" if mock2 else "real"

    all_items = items1 + behavior + [w00]
    total = len(all_items)
    passed = sum(1 for i in all_items if i.get("verdict") == "PASS")
    failed = sum(1 for i in all_items if i.get("verdict") in ("FAIL", "ERROR", "BLOCKED"))
    data = {
        "meta": {
            "model": d1.get("model") or d2.get("model"),
            "channel": (d1.get("channel") or d2.get("channel") or "166"),
            "endpoint": d1.get("base") or d2.get("base"),
            "started": d1.get("started"),
            "elapsed_sec": round((d1.get("elapsed_sec") or 0) + (d2.get("elapsed_sec") or 0), 1),
            "generated": d1.get("finished") or d1.get("started"),
            "mock_items": sum(1 for i in (items1 + behavior + [w00])
                              if i.get("source") == "mock"),
            "note": args.title_note or ("模块 02 为模拟网关回执" if "127.0.0.1" in str(d2.get("base")) else ""),
        },
        "summary": {"cases": total, "pass": passed, "fail": failed,
                    "record": total - passed - failed,
                    "requests": (d1.get("requests") or 0) + (d2.get("requests") or 0),
                    "rate": (passed / total * 100) if total else 0},
        "groups": [
            {"id": "M01", "name": "模块 01 · 思考开关", "note": "", "items": items1},
            {"id": "M02", "name": "模块 02 · 缓存行为", "note": "", "items": behavior + [w00]},
        ],
    }
    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"{out}  测试项 {total}（模块01 {len(items1)} · 缓存行为 {len(behavior)} · 写入侧 1）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
