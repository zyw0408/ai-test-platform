# -*- coding: utf-8 -*-
"""渠道 455（kimi-k3.1-pro）三协议思维链矩阵 runner（确定性，无 LLM）。

用法：
  python matrix_runner.py --case <id> [--case <id> ...]
  python matrix_runner.py --list
证据落盘：<evidence-dir>/<case>.txt + results.json（每个 case 一个断言包）
"""
import argparse
import json
import os
import sys
import time
import urllib.error
import urllib.request

sys.path.insert(0, r"D:\AI接入测试平台\scripts")
import site_creds as S

BASE = "https://pinducloud.com.cn"
CHANNEL = "455"
MODEL = "kimi-k3.1-pro"
EVID = r"D:\AI接入测试平台\_tasks\455_thinking_evidence"

Q_TRICK = "一个农夫有17只羊，除了9只以外都死了，还剩几只？先思考再回答。"
Q_MATH = "求 3^7 的值，并通过连乘逐步推导。"


def pin_key():
    return S.resolve("cn", "token") + "-" + CHANNEL


# ---------------- case 定义 ----------------
def chat_body(extra, stream, max_tokens=512, msgs=None, q=Q_TRICK):
    b = {"model": MODEL,
         "messages": msgs or [{"role": "user", "content": q}],
         "max_tokens": max_tokens, "stream": stream}
    b.update(extra or {})
    return b


def msg_body(extra, stream, max_tokens=512, msgs=None, q=Q_TRICK):
    b = {"model": MODEL, "max_tokens": max_tokens, "stream": stream,
         "messages": msgs or [{"role": "user", "content": q}]}
    b.update(extra or {})
    return b


def resp_body(extra, stream, msgs=None, q=Q_TRICK, max_out=512):
    b = {"model": MODEL, "input": q, "max_output_tokens": max_out, "stream": stream}
    b.update(extra or {})
    return b


# 多轮回传用例：把上一轮 thinking（空 signature）+ text 原样带回
ROUNDTRIP_MSGS = [
    {"role": "user", "content": "9.11 和 9.9 哪个大？"},
    {"role": "assistant", "content": [
        {"type": "thinking", "thinking": "Compare decimals: 9.9 > 9.11.", "signature": ""},
        {"type": "text", "text": "9.9 更大。"},
    ]},
    {"role": "user", "content": "那 9.11 和 9.90 呢？"},
]

CASES = {
    # ---- OpenAI chat ----
    "chat_ns_default": ("chat", lambda: chat_body({}, False)),
    "chat_ns_thinking_enabled": ("chat", lambda: chat_body({"thinking": {"type": "enabled"}}, False)),
    "chat_ns_thinking_disabled": ("chat", lambda: chat_body({"thinking": {"type": "disabled"}}, False)),
    "chat_s_default": ("chat", lambda: chat_body({}, True)),
    "chat_s_thinking_disabled": ("chat", lambda: chat_body({"thinking": {"type": "disabled"}}, True)),
    "chat_ns_max_tokens_16": ("chat", lambda: chat_body({}, False, max_tokens=16)),

    # ---- Anthropic messages ----
    "msg_ns_default": ("messages", lambda: msg_body({}, False)),
    "msg_ns_thinking_1k": ("messages", lambda: msg_body({"thinking": {"type": "enabled", "budget_tokens": 1024}}, False)),
    "msg_ns_thinking_8k": ("messages", lambda: msg_body({"thinking": {"type": "enabled", "budget_tokens": 8192}}, False, max_tokens=4096)),
    "msg_ns_thinking_disabled": ("messages", lambda: msg_body({"thinking": {"type": "disabled"}}, False)),
    "msg_s_default": ("messages", lambda: msg_body({}, True)),
    "msg_s_thinking_1k": ("messages", lambda: msg_body({"thinking": {"type": "enabled", "budget_tokens": 1024}}, True)),
    "msg_s_thinking_disabled": ("messages", lambda: msg_body({"thinking": {"type": "disabled"}}, True)),
    "msg_ns_multiturn_roundtrip": ("messages", lambda: msg_body({}, False, msgs=ROUNDTRIP_MSGS)),
    "msg_s_max_tokens_16": ("messages", lambda: msg_body({}, True, max_tokens=16)),

    # ---- Responses ----
    "resp_ns_default": ("responses", lambda: resp_body({}, False)),
    "resp_ns_effort_low": ("responses", lambda: resp_body({"reasoning": {"effort": "low"}}, False)),
    "resp_ns_effort_high": ("responses", lambda: resp_body({"reasoning": {"effort": "high"}}, False)),
    "resp_ns_summary_none": ("responses", lambda: resp_body({"reasoning": {"effort": "medium", "summary": "none"}}, False)),
    "resp_s_default": ("responses", lambda: resp_body({}, True)),
    "resp_s_effort_high": ("responses", lambda: resp_body({"reasoning": {"effort": "high"}}, True)),
    "resp_ns_math": ("responses", lambda: resp_body({}, False, q=Q_MATH)),
}

PATHS = {"chat": "/v1/chat/completions", "messages": "/v1/messages", "responses": "/v1/responses"}


# ---------------- 发送 ----------------
def send(path, body, timeout=300):
    req = urllib.request.Request(
        BASE + path, data=json.dumps(body, ensure_ascii=False).encode(),
        headers={"Authorization": "Bearer " + pin_key(),
                 "Content-Type": "application/json",
                 "Accept": "text/event-stream" if body.get("stream") else "application/json"},
        method="POST")
    t0 = time.time()
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.getcode(), round((time.time() - t0) * 1000, 1), r.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        return e.code, round((time.time() - t0) * 1000, 1), e.read().decode("utf-8", "replace")
    except Exception as e:
        return 0, round((time.time() - t0) * 1000, 1), "%s: %s" % (type(e).__name__, e)


def sse_events(body):
    out = []
    for block in body.replace("\r\n", "\n").split("\n\n"):
        if not block.strip():
            continue
        name, data = None, []
        for line in block.split("\n"):
            if line.startswith("event:"):
                name = line[6:].strip()
            elif line.startswith("data:"):
                data.append(line[5:].lstrip())
        raw = "\n".join(data)
        try:
            out.append((name, json.loads(raw)))
        except Exception:
            out.append((name, raw))
    return out


# ---------------- 断言 ----------------
def trunc(s, n=60):
    s = s or ""
    return s[:n] + ("…" if len(s) > n else "")


def analyze_chat(ns, code, raw):
    r = {"protocol": "chat", "http": code}
    if code != 200:
        r["error"] = trunc(raw, 300)
        return r
    if ns:
        d = json.loads(raw)
        m = (d.get("choices") or [{}])[0].get("message") or {}
        rc, ct = m.get("reasoning_content"), m.get("content")
        u = d.get("usage") or {}
        r.update(thinking_present=bool(rc), thinking_chars=len(rc or ""), text_chars=len(ct or ""),
                 thinking_preview=trunc(rc), text_preview=trunc(ct),
                 finish=(d.get("choices") or [{}])[0].get("finish_reason"),
                 usage=u, model=d.get("model"))
    else:
        ev = [o for _, o in sse_events(raw) if isinstance(o, dict)]
        think = "".join(((o.get("choices") or [{}])[0].get("delta") or {}).get("reasoning_content") or "" for o in ev)
        text = "".join(((o.get("choices") or [{}])[0].get("delta") or {}).get("content") or "" for o in ev)
        chunks = [len(((o.get("choices") or [{}])[0].get("delta") or {}).get("reasoning_content") or "") for o in ev]
        chunks = [c for c in chunks if c]
        usage = next((o["usage"] for o in ev if o.get("usage")), None)
        fin = next((((o.get("choices") or [{}])[0]).get("finish_reason") for o in ev
                    if ((o.get("choices") or [{}])[0]).get("finish_reason")), None)
        r.update(thinking_present=bool(think), thinking_chars=len(think), text_chars=len(text),
                 thinking_chunks=len(chunks), thinking_max_delta=max(chunks) if chunks else 0,
                 thinking_preview=trunc(think), text_preview=trunc(text),
                 done_sent=raw.rstrip().endswith("[DONE]"), finish=fin, usage=usage)
    return r


def analyze_messages(ns, code, raw):
    r = {"protocol": "messages", "http": code}
    if code != 200:
        r["error"] = trunc(raw, 300)
        return r
    if ns:
        d = json.loads(raw)
        blocks = d.get("content") or []
        th = [b for b in blocks if b.get("type") == "thinking"]
        tx = [b for b in blocks if b.get("type") == "text"]
        th_text = th[0].get("thinking", "") if th else ""
        tx_text = tx[0].get("text", "") if tx else ""
        u = d.get("usage") or {}
        r.update(block_types=[b.get("type") for b in blocks],
                 thinking_present=bool(th), thinking_chars=len(th_text),
                 thinking_has_signature_field=bool(th and "signature" in th[0]),
                 thinking_signature_len=len((th[0].get("signature") or "")) if th else 0,
                 text_chars=len(tx_text), thinking_preview=trunc(th_text), text_preview=trunc(tx_text),
                 stop_reason=d.get("stop_reason"), usage=u, model=d.get("model"),
                 first_block=blocks[0].get("type") if blocks else None)
    else:
        evs = sse_events(raw)
        starts = [o for n, o in evs if isinstance(o, dict) and o.get("type") == "content_block_start"]
        deltas = [o for n, o in evs if isinstance(o, dict) and o.get("type") == "content_block_delta"]
        th_deltas = [o for o in deltas if (o.get("delta") or {}).get("type") == "thinking_delta"]
        sig_deltas = [o for o in deltas if (o.get("delta") or {}).get("type") == "signature_delta"]
        tx_deltas = [o for o in deltas if (o.get("delta") or {}).get("type") == "text_delta"]
        th = "".join((o["delta"].get("thinking") or "") for o in th_deltas)
        tx = "".join((o["delta"].get("text") or "") for o in tx_deltas)
        lens = [len((o["delta"].get("thinking") or "")) for o in th_deltas]
        md = next((o for n, o in evs if isinstance(o, dict) and o.get("type") == "message_delta"), None)
        r.update(start_blocks=[(o.get("index"), (o.get("content_block") or {}).get("type"),
                                repr((o.get("content_block") or {}).get("signature"))) for o in starts],
                 thinking_present=bool(th), thinking_chars=len(th),
                 thinking_chunks=len(th_deltas), thinking_max_delta=max(lens) if lens else 0,
                 signature_delta_count=len(sig_deltas),
                 text_chunks=len(tx_deltas), text_chars=len(tx),
                 thinking_preview=trunc(th), text_preview=trunc(tx),
                 has_message_stop=any(isinstance(o, dict) and o.get("type") == "message_stop" for _, o in evs),
                 stop_reason=((md or {}).get("delta") or {}).get("stop_reason"),
                 usage=((md or {}).get("usage")))
    return r


def analyze_responses(ns, code, raw):
    r = {"protocol": "responses", "http": code}
    if code != 200:
        r["error"] = trunc(raw, 300)
        return r
    if ns:
        d = json.loads(raw)
        out = d.get("output") or []
        ri = [o for o in out if o.get("type") == "reasoning"]
        mi = [o for o in out if o.get("type") == "message"]
        summ = ""
        if ri:
            summ = "".join(p.get("text", "") for p in (ri[0].get("summary") or []))
        rtext = ""
        if ri:
            rtext = "".join(p.get("text", "") for p in (ri[0].get("content") or []) if isinstance(p, dict))
        txt = ""
        if mi:
            txt = "".join(p.get("text", "") for p in (mi[0].get("content") or []))
        r.update(output_types=[o.get("type") for o in out],
                 thinking_present=bool(ri), thinking_chars=len(summ),
                 reasoning_content_chars=len(rtext),
                 encrypted_content=bool(ri and ri[0].get("encrypted_content")),
                 summary_parts=len(ri[0].get("summary") or []) if ri else 0,
                 thinking_preview=trunc(summ), text_preview=trunc(txt), text_chars=len(txt),
                 status=d.get("status"), usage=d.get("usage"), model=d.get("model"))
    else:
        evs = sse_events(raw)
        names = [n for n, _ in evs]
        rs_deltas = [o for n, o in evs if isinstance(o, dict) and o.get("type") == "response.reasoning_summary_text.delta"]
        rt_deltas = [o for n, o in evs if isinstance(o, dict) and o.get("type") == "response.reasoning_text.delta"]
        ot_deltas = [o for n, o in evs if isinstance(o, dict) and o.get("type") == "response.output_text.delta"]
        summ = "".join(o.get("delta") or "" for o in rs_deltas)
        txt = "".join(o.get("delta") or "" for o in ot_deltas)
        seqs = [o.get("sequence_number") for _, o in evs if isinstance(o, dict) and "sequence_number" in o]
        r.update(events=sorted(set(names)),
                 thinking_present=bool(rs_deltas), thinking_chars=len(summ),
                 summary_delta_count=len(rs_deltas),
                 summary_max_delta=max([len(o.get("delta") or "") for o in rs_deltas]) if rs_deltas else 0,
                 reasoning_text_delta_count=len(rt_deltas),
                 text_delta_count=len(ot_deltas), text_chars=len(txt),
                 thinking_preview=trunc(summ), text_preview=trunc(txt),
                 seq_monotonic=(seqs == sorted(seqs) and len(set(seqs)) == len(seqs)) if seqs else None,
                 has_completed=any(n == "response.completed" for n in names))
    return r


ANALYZERS = {"chat": analyze_chat, "messages": analyze_messages, "responses": analyze_responses}


def run_case(cid):
    proto, build = CASES[cid]
    body = build()
    code, ms, raw = send(PATHS[proto], body)
    os.makedirs(EVID, exist_ok=True)
    with open(os.path.join(EVID, cid + ".txt"), "w", encoding="utf-8") as f:
        f.write("CASE %s\nPATH %s\nSTATUS %s\nMS %s\nREQUEST %s\n\n%s"
                % (cid, PATHS[proto], code, ms, json.dumps(body, ensure_ascii=False), raw))
    res = ANALYZERS[proto](not body.get("stream"), code, raw)
    res.update(case=cid, ms=ms, raw_bytes=len(raw), stream=bool(body.get("stream")))
    return res


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--case", action="append", default=[])
    ap.add_argument("--list", action="store_true")
    a = ap.parse_args()
    if a.list:
        print("\n".join(CASES))
        return
    todo = a.case or list(CASES)
    out = []
    for cid in todo:
        if cid not in CASES:
            print("UNKNOWN CASE:", cid)
            continue
        res = run_case(cid)
        out.append(res)
        print("%-32s http=%-3s %7sms think=%-4s chunks=%-3s sig=%-3s %s"
              % (cid, res.get("http"), res.get("ms"),
                 res.get("thinking_chars", "-"), res.get("thinking_chunks", res.get("summary_delta_count", "-")),
                 res.get("signature_delta_count", res.get("thinking_signature_len", "-")),
                 trunc(res.get("error") or res.get("thinking_preview"), 50)))
    path = os.path.join(EVID, "results.json")
    prev = {}
    if os.path.exists(path):
        try:
            prev = {r["case"]: r for r in json.load(open(path, encoding="utf-8"))}
        except Exception:
            prev = {}
    for r in out:
        prev[r["case"]] = r
    os.makedirs(EVID, exist_ok=True)
    json.dump(list(prev.values()), open(path, "w", encoding="utf-8"), ensure_ascii=False, indent=1)
    print("\nresults ->", path)


if __name__ == "__main__":
    main()
