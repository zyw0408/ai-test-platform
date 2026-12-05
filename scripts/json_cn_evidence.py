# -*- coding: utf-8 -*-
"""3.8.4 中文值场景 —— 失败样本完整取证（含 request id）

对每个失败样本，完整保留：
  · 请求头 + 请求体（Authorization 已脱敏）
  · 响应头 + 响应体（字节级 dechunk 后的完整原文）
  · request id（响应头 X-Request-Id / X-Oneapi-Request-Id 等，或 body 内 (request id: xxx)）

用法：
  python scripts/json_cn_evidence.py --channel 421 --rounds 6
"""
import argparse, json, os, re, socket, ssl, sys, time
from datetime import datetime

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from cache_ttl_tier_verify import get_admin_key, base_key, GW_HOST, GW_PORT
from json_cn_value_final import bytes_dechunk, judge, PROMPT, JOBJ

RID_HEADERS = ("x-request-id", "x-oneapi-request-id", "x-new-api-request-id",
               "request-id", "x-requestid", "traceparent", "x-trace-id")


def mask(k):
    return "<masked>-" + k.rsplit("-", 1)[-1]


def do_call(model, key, prompt, fmt, max_tokens, stream, timeout=240):
    body = {"model": model,
            "messages": [{"role": "user", "content": prompt}],
            "max_tokens": max_tokens, "temperature": 1.0, "stream": stream}
    if fmt:
        body["response_format"] = fmt
    data = json.dumps(body, ensure_ascii=False).encode("utf-8")

    req_head = (f"POST /v1/chat/completions HTTP/1.1\r\nHost: {GW_HOST}\r\n"
                f"Content-Type: application/json\r\nContent-Length: {len(data)}\r\n"
                f"Authorization: Bearer {key}\r\nAccept: */*\r\nConnection: close\r\n")
    req_raw = (req_head + "\r\n").encode("utf-8") + data

    t0 = time.time()
    raw = b""
    err = None
    try:
        ctx = ssl.create_default_context()
        with socket.create_connection((GW_HOST, GW_PORT), timeout=timeout) as s:
            with ctx.wrap_socket(s, server_hostname=GW_HOST) as ss:
                ss.sendall(req_raw)
                while True:
                    c = ss.recv(65536)
                    if not c:
                        break
                    raw += c
    except Exception as ex:
        err = f"{type(ex).__name__}: {ex}"
    ms = int((time.time() - t0) * 1000)

    head, _, payload = raw.partition(b"\r\n\r\n")
    ht = head.decode("latin-1")
    chunked = "transfer-encoding: chunked" in ht.lower()
    body_text = (bytes_dechunk(payload) if chunked else payload).decode("utf-8", "replace")

    rid = {}
    for line in ht.split("\r\n")[1:]:
        k, _, v = line.partition(":")
        if k.strip().lower() in RID_HEADERS:
            rid[k.strip()] = v.strip()
    found = re.findall(r"request id:\s*([0-9a-zA-Z\-]+)", body_text)
    req_ids = sorted(set(found))

    return {
        "ms": ms, "error": err, "chunked": chunked,
        "status": ht.split("\r\n")[0] if ht else None,
        "resp_head": ht,
        "resp_body": body_text,
        "req_head": (req_head + "Authorization: Bearer " + mask(key) + "\r\n").replace(
            "Authorization: Bearer " + key, "Authorization: Bearer " + mask(key)),
        "req_body": json.dumps(body, ensure_ascii=False, indent=1),
        "rid_headers": rid, "rid_in_body": req_ids,
        "rid_best": (next(iter(rid.values()), None) or (req_ids[0] if req_ids else None)),
        "version": next((l.split(":", 1)[1].strip() for l in ht.split("\r\n")
                         if l.lower().startswith("x-new-api-version")), None),
    }


def extract(r):
    """从完整响应体里取出 content / usage / finish"""
    if r.get("error"):
        return None, None, None
    try:
        if r["chunked"] and r["resp_body"].lstrip().startswith("event:") or \
           (r["chunked"] and "data:" in r["resp_body"][:200]):
            parts, usage, fin = [], {}, None
            for line in r["resp_body"].splitlines():
                s = line.strip()
                if not s.startswith("data:"):
                    continue
                seg = s[5:].strip()
                if seg in ("", "[DONE]"):
                    continue
                try:
                    o = json.loads(seg)
                except Exception:
                    continue
                for ch in (o.get("choices") or []):
                    d = ch.get("delta") or {}
                    if d.get("content"):
                        parts.append(d["content"])
                    if ch.get("finish_reason"):
                        fin = ch["finish_reason"]
                if o.get("usage"):
                    usage.update(o["usage"])
            return "".join(parts), usage, fin
        b = json.loads(r["resp_body"])
        ch = b.get("choices") or []
        if not ch:
            return None, b.get("usage"), None
        return ((ch[0].get("message") or {}).get("content"),
                b.get("usage"), ch[0].get("finish_reason"))
    except Exception as ex:
        return None, None, f"解析失败 {type(ex).__name__}: {ex}"


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--channel", default="421")
    ap.add_argument("--model", default="kimi-k3.1-pro")
    ap.add_argument("--rounds", type=int, default=6)
    ap.add_argument("--max-tokens", type=int, default=1024)
    ap.add_argument("--out", default=None)
    a = ap.parse_args()
    key = f"{base_key(get_admin_key())}-{a.channel}"

    print("=" * 100)
    print(f"3.8.4 中文值场景 · 失败样本取证  （渠道 {a.channel} / {a.model} / 每模式 {a.rounds} 轮）")
    print("=" * 100)
    print("提示词：")
    print("  " + PROMPT)
    print("=" * 100)

    modes = [("官方同款 · response_format=json_object", JOBJ, False),
             ("官方同款 · response_format=json_object", JOBJ, True),
             ("对照 · 不传 response_format", None, False),
             ("对照 · 不传 response_format", None, True)]

    doc = {"channel": a.channel, "model": a.model, "prompt": PROMPT,
           "max_tokens": a.max_tokens, "rounds": a.rounds,
           "at": datetime.now().isoformat(timespec="seconds"), "groups": []}

    for label, fmt, stream in modes:
        gname = f"{label} · {'流式' if stream else '非流式'}"
        print()
        print("#" * 100)
        print(gname)
        print("#" * 100)
        rows = []
        for i in range(1, a.rounds + 1):
            r = do_call(a.model, key, PROMPT, fmt, a.max_tokens, stream)
            content, usage, fin = extract(r)
            ok, why = (judge(content) if content is not None
                       else (False, r.get("error") or "无 content"))
            row = {"i": i, "ok": ok, "why": why, "content": content,
                   "usage": usage, "finish": fin, **r}
            rows.append(row)
            mark = "OK  " if ok else "FAIL"
            print(f"  [{mark}] #{i}  {r['status']}  {r['ms']}ms  "
                  f"request_id={r['rid_best'] or '（响应头未回传）'}")
            if not ok:
                print(f"         content = {content!r}")
                print(f"         原因    = {why}")
        doc["groups"].append({"group": gname, "fmt": fmt, "stream": stream,
                              "legal": sum(1 for x in rows if x["ok"]),
                              "n": a.rounds, "rows": rows})

    out = a.out or f"reports/json_cn_evidence_{a.channel}.json"
    json.dump(doc, open(out, "w", encoding="utf-8"), ensure_ascii=False, indent=1)
    print()
    print("=" * 100)
    for g in doc["groups"]:
        print(f"  {g['group']:<48} 合法 {g['legal']}/{g['n']}")
    print(f"\n已落盘 {out}")


if __name__ == "__main__":
    main()
