# -*- coding: utf-8 -*-
"""354 vs 424 渠道指纹对照。

输入：_tasks/fp/ch354_raw.json、_tasks/fp/ch424_raw.json（probe_three_protocols_by_channel 产出）
输出：控制台对照矩阵 + _tasks/fp/cmp_354_424.json（供报告复用）

比对维度：
  A 关键上游指纹头（msh-* / via / alt-svc / x-trace-id / x-amzn-* / envoy ...）
  B 头部集合差异（354-only / 424-only / 共有）
  C 响应体 id 格式族（chat / messages / responses）
  D usage 键集（三协议非流式）
  E 流式首帧与帧形态（messages 的 input_tokens、signature、stop_sequence；chat 帧键并集；responses 事件类型）
  F 回显字段（model、object、created、service_tier、system_fingerprint）
  G Jaccard 相似度（头部 / usage 键 / 顶层字段）
"""
import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
FP = ROOT / "_tasks" / "fp"
CHS = ["354", "424"]
REQS = ["chat_nonstream", "chat_stream", "anthropic_nonstream", "anthropic_stream",
        "responses_nonstream", "responses_stream"]

# 上游/网关身份头（分三组，便于判读）
HDR_UPSTREAM = ["msh-gid", "msh-org-id", "msh-project-id", "msh-request-id", "msh-uid",
                "msh-trace-mode", "msh-usage-cache-write-tokens-1h",
                "msh-usage-cache-write-tokens-5m", "msh-context-cache-token-boosted-nvme",
                "x-internal-adhoc-canary", "via", "alt-svc", "x-trace-id",
                "x-amzn-requestid", "x-envoy-upstream-service-time", "server",
                "strict-transport-security", "set-cookie", "cf-ray"]
HDR_GATEWAY = ["x-new-api-version", "x-new-api-request-id", "x-new-api-cache-write-usage",
               "x-oneapi-request-id", "x-request-id", "x-client-request-id",
               "x-gptload-request-id"]
HDR_CORS = ["access-control-allow-origin", "access-control-allow-methods",
            "access-control-allow-headers", "access-control-expose-headers",
            "referrer-policy", "x-content-type-options", "x-frame-options",
            "permissions-policy", "cross-origin-opener-policy", "cross-origin-resource-policy"]


def load(ch):
    p = FP / ("ch%s_raw.json" % ch)
    if not p.is_file():
        sys.exit("缺少抓包文件: %s" % p)
    return json.loads(p.read_text(encoding="utf-8"))


def idfam(s):
    if not isinstance(s, str):
        return "None"
    pats = [
        (r"chatcmpl-[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", "chatcmpl-UUID"),
        (r"chatcmpl-[0-9a-f]{24}", "chatcmpl-24hex"),
        (r"chatcmpl-\d{18}[0-9A-Za-z]+", "chatcmpl-请求号式"),
        (r"chatcmpl-[0-9a-z]{40,}", "chatcmpl-长base36"),
        (r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", "裸UUID"),
        (r"[0-9a-f]{40,}", "裸长hex"),
        (r"resp_[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", "resp_UUID"),
        (r"resp_[0-9a-z]+", "resp_小写串"),
        (r"msg_[0-9a-z]+", "msg_小写串"),
        (r"msg_[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", "msg_UUID"),
    ]
    for pat, name in pats:
        if re.fullmatch(pat, s):
            return name
    return "其他:" + s[:30]


def sse_events(rec):
    """把 raw_sse_lines 解析成 [(event, obj)]，忽略空行与 [DONE]。"""
    out = []
    ev = None
    for item in rec.get("raw_sse_lines") or []:
        line = item.get("line", "") if isinstance(item, dict) else str(item)
        if line.startswith("event:"):
            ev = line[6:].strip()
        elif line.startswith("data:"):
            raw = line[5:].strip()
            if raw == "[DONE]":
                out.append((ev, "[DONE]"))
                ev = None
                continue
            try:
                out.append((ev, json.loads(raw)))
            except Exception:
                out.append((ev, raw[:120]))
            ev = None
    return out


def jac(a, b):
    a, b = set(a), set(b)
    return 0.0 if not (a or b) else len(a & b) / len(a | b)


def main():
    D = {ch: load(ch) for ch in CHS}
    R = {ch: D[ch]["requests"] for ch in CHS}
    report = {}

    # ---------- A/B 头部 ----------
    print("=" * 104)
    print("A. 关键身份头矩阵（●=有  ·=无）")
    print("=" * 104)
    print("%-40s %-16s %-16s" % ("header", "354 非流式", "424 非流式"))
    hdr_ns = {ch: (R[ch]["chat_nonstream"].get("headers") or {}) for ch in CHS}
    hdr_s = {ch: (R[ch]["chat_stream"].get("headers") or {}) for ch in CHS}
    for group, lst in (("上游指纹", HDR_UPSTREAM), ("网关头", HDR_GATEWAY), ("CORS/安全", HDR_CORS)):
        print("\n-- %s" % group)
        for h in lst:
            a = "●" if h in hdr_ns["354"] else "·"
            b = "●" if h in hdr_ns["424"] else "·"
            if a == "·" and b == "·":
                continue
            va = (hdr_ns["354"].get(h) or "")[:30]
            vb = (hdr_ns["424"].get(h) or "")[:30]
            print("  %-38s %s %-28s %s %-28s" % (h, a, va, b, vb))
    for ch in CHS:
        print("\n[%s] chat 非流式 头 %d 个，流式头 %d 个" % (ch, len(hdr_ns[ch]), len(hdr_s[ch])))

    only = {ch: sorted(set(hdr_ns[ch]) - set(hdr_ns[CHS[1 - i]])) for i, ch in enumerate(CHS)}
    print("\n-- 头部差集")
    for ch in CHS:
        other = "424" if ch == "354" else "354"
        print("  仅 %s 有（相对 %s）: %s" % (ch, other, ", ".join(only[ch]) or "无"))
    report["headers_ns"] = {ch: hdr_ns[ch] for ch in CHS}
    report["headers_stream"] = {ch: hdr_s[ch] for ch in CHS}
    report["headers_only"] = only

    # ---------- C id 格式族 ----------
    print("\n" + "=" * 104)
    print("C. 响应体 id 格式族")
    print("=" * 104)
    idrows = {}
    for proto, key in (("chat", "chat_nonstream"), ("messages", "anthropic_nonstream"),
                       ("responses", "responses_nonstream")):
        row = {}
        for ch in CHS:
            b = R[ch][key].get("body") or {}
            row[ch] = (idfam(b.get("id")), b.get("id"))
        idrows[proto] = row
        print("  %-10s 354=%-18s %s" % (proto, row["354"][0], row["354"][1]))
        print("  %-10s 424=%-18s %s" % ("", row["424"][0], row["424"][1]))
    report["id_family"] = {k: {ch: v[ch][0] for ch in CHS} for k, v in idrows.items()}

    # ---------- D usage 键集 ----------
    print("\n" + "=" * 104)
    print("D. usage 键集（非流式）")
    print("=" * 104)
    usage = {}
    for proto, key in (("chat", "chat_nonstream"), ("messages", "anthropic_nonstream"),
                       ("responses", "responses_nonstream")):
        usage[proto] = {}
        for ch in CHS:
            b = R[ch][key].get("body") or {}
            usage[proto][ch] = sorted(b.get("usage") or {})
        a, b = usage[proto]["354"], usage[proto]["424"]
        print("\n  [%s] Jaccard=%.2f  354=%d 键 / 424=%d 键" % (proto, jac(a, b), len(a), len(b)))
        print("    354: %s" % ", ".join(a))
        print("    424: %s" % ", ".join(b))
        if set(a) - set(b):
            print("    仅 354: %s" % ", ".join(sorted(set(a) - set(b))))
        if set(b) - set(a):
            print("    仅 424: %s" % ", ".join(sorted(set(b) - set(a))))
    report["usage"] = usage

    # ---------- E 流式形态 ----------
    print("\n" + "=" * 104)
    print("E. 流式形态")
    print("=" * 104)
    stream = {}
    for ch in CHS:
        stream[ch] = {}
        # chat
        ev = sse_events(R[ch]["chat_stream"])
        objs = [o for _, o in ev if isinstance(o, dict)]
        keyu = sorted({k for o in objs for k in o})
        sf = sorted({json.dumps(o.get("system_fingerprint")) for o in objs if "system_fingerprint" in o})
        stream[ch]["chat"] = {
            "data_count": sum(1 for _, o in ev if o != "[DONE]"),
            "done": any(o == "[DONE]" for _, o in ev),
            "frame_key_union": keyu,
            "system_fingerprint": sf,
            "service_tier": sorted({json.dumps(o.get("service_tier")) for o in objs if "service_tier" in o}),
            "id_family": idfam(objs[0].get("id")) if objs else "None",
        }
        # messages
        ev = sse_events(R[ch]["anthropic_stream"])
        types = [o.get("type") for _, o in ev if isinstance(o, dict) and o.get("type")]
        ms = next((o for _, o in ev if isinstance(o, dict) and o.get("type") == "message_start"), {})
        usage_in = ((ms.get("message") or {}).get("usage") or {})
        cbs = [o for _, o in ev if isinstance(o, dict) and o.get("type") == "content_block_start"]
        sig = [(b.get("content_block") or {}).get("signature") for b in cbs]
        md = next((o for _, o in ev if isinstance(o, dict) and o.get("type") == "message_delta"), {})
        stream[ch]["messages"] = {
            "events": types,
            "first_usage": usage_in,
            "content_block_start_signature": sig,
            "message_delta_keys": sorted(md),
            "delta_keys": sorted(md.get("delta") or {}),
            "stop_sequence_in_delta": "stop_sequence" in (md.get("delta") or {}),
            "signature_delta_count": types.count("signature_delta"),
            "thinking_delta_count": types.count("thinking_delta"),
        }
        # responses
        ev = sse_events(R[ch]["responses_stream"])
        rtypes = [o.get("type") for _, o in ev if isinstance(o, dict) and o.get("type")]
        cre = next((o for _, o in ev if isinstance(o, dict) and o.get("type") == "response.created"), {})
        stream[ch]["responses"] = {
            "event_types": sorted(set(rtypes)),
            "event_count": len(rtypes),
            "id_family": idfam(((cre.get("response") or {}).get("id"))),
            "summary_delta_count": rtypes.count("response.reasoning_summary_text.delta"),
            "reasoning_text_delta_count": rtypes.count("response.reasoning_text.delta"),
            "output_text_delta_count": rtypes.count("response.output_text.delta"),
        }
    for proto in ("chat", "messages", "responses"):
        print("\n-- %s 流式" % proto)
        for ch in CHS:
            print("   %s: %s" % (ch, json.dumps(stream[ch][proto], ensure_ascii=False)))
    report["stream"] = stream

    # ---------- F 回显 ----------
    print("\n" + "=" * 104)
    print("F. 回显与顶层字段")
    print("=" * 104)
    echo = {}
    for proto, key in (("chat", "chat_nonstream"), ("messages", "anthropic_nonstream"),
                       ("responses", "responses_nonstream")):
        echo[proto] = {}
        for ch in CHS:
            b = R[ch][key].get("body") or {}
            echo[proto][ch] = {
                "top_keys": sorted(b),
                "model": b.get("model"),
                "object": b.get("object"),
                "created": b.get("created"),
                "service_tier": b.get("service_tier", "<absent>"),
                "system_fingerprint": b.get("system_fingerprint", "<absent>"),
            }
        print("\n  [%s] 354 top=%s" % (proto, ",".join(echo[proto]["354"]["top_keys"])))
        print("  [%s] 424 top=%s" % (" " * len(proto), ",".join(echo[proto]["424"]["top_keys"])))
        for f in ("model", "object", "created", "service_tier", "system_fingerprint"):
            print("      %-20s 354=%-24s 424=%s" % (f, str(echo[proto]["354"][f])[:24],
                                                    str(echo[proto]["424"][f])[:30]))
    report["echo"] = echo

    # ---------- G 相似度 ----------
    print("\n" + "=" * 104)
    print("G. 相似度（Jaccard，1.00=完全一致）")
    print("=" * 104)
    sim = {}
    dims = [
        ("非流式响应头", lambda ch: list(hdr_ns[ch])),
        ("流式响应头", lambda ch: list(hdr_s[ch])),
        ("chat 顶层字段", lambda ch: list((R[ch]["chat_nonstream"].get("body") or {}))),
        ("messages 顶层字段", lambda ch: list((R[ch]["anthropic_nonstream"].get("body") or {}))),
        ("responses 顶层字段", lambda ch: list((R[ch]["responses_nonstream"].get("body") or {}))),
        ("chat usage", lambda ch: usage["chat"][ch]),
        ("messages usage", lambda ch: usage["messages"][ch]),
        ("responses usage", lambda ch: usage["responses"][ch]),
        ("chat 流式帧键", lambda ch: stream[ch]["chat"]["frame_key_union"]),
        ("messages 事件类型", lambda ch: stream[ch]["messages"]["events"]),
        ("responses 事件类型", lambda ch: stream[ch]["responses"]["event_types"]),
    ]
    for name, fn in dims:
        v = jac(fn("354"), fn("424"))
        sim[name] = round(v, 3)
        print("  %-22s %.2f" % (name, v))
    report["similarity"] = sim

    out = FP / "cmp_354_424.json"
    out.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print("\n[saved] %s" % out)


if __name__ == "__main__":
    main()
