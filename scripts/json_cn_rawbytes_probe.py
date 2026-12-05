# -*- coding: utf-8 -*-
"""3.8.4 · 原始报文字节级取证

目的：
  Q1 引号污染发生在哪一层？—— 直接看 HTTP 响应体的原始字节，
     确认 content 里的 ASCII 双引号是否已被替换成全角引号 / 单引号。
  Q2 网关是否把 response_format 转成提示注入？—— 对比同一 prompt 在不同
     response_format 下的 prompt_tokens 差值，并尝试让模型复述其收到的指令。
  Q3 流式与非流式是否一致？
"""
import argparse, json, os, socket, ssl, sys, time
from datetime import datetime

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from cache_ttl_tier_verify import get_admin_key, base_key, GW_HOST, GW_PORT, dechunk

PROMPT = ('请以 JSON 对象输出一首中国古诗及其作者，必须且只包含 poem 与 author 两个键，'
          '值均使用中文。形如 {"poem": "……", "author": "……"}。不要输出任何解释或 Markdown 代码块。')
JOBJ = {"type": "json_object"}
JSCHEMA = {"type": "json_schema", "json_schema": {
    "name": "poem_obj", "strict": True,
    "schema": {"type": "object",
               "properties": {"poem": {"type": "string"}, "author": {"type": "string"}},
               "required": ["poem", "author"], "additionalProperties": False}}}


def raw_call(model, key, body, timeout=240):
    data = json.dumps(body, ensure_ascii=False).encode("utf-8")
    req = (f"POST /v1/chat/completions HTTP/1.1\r\nHost: {GW_HOST}\r\n"
           f"Content-Type: application/json\r\nContent-Length: {len(data)}\r\n"
           f"Authorization: Bearer {key}\r\nAccept: */*\r\nConnection: close\r\n\r\n"
           ).encode("utf-8") + data
    t0 = time.time()
    raw = b""
    ctx = ssl.create_default_context()
    with socket.create_connection((GW_HOST, GW_PORT), timeout=timeout) as s:
        with ctx.wrap_socket(s, server_hostname=GW_HOST) as ss:
            ss.sendall(req)
            while True:
                b = ss.recv(65536)
                if not b:
                    break
                raw += b
    head, _, br = raw.partition(b"\r\n\r\n")
    ht = head.decode("latin-1")
    if "chunked" in ht.lower():
        br_text = dechunk(br.decode("utf-8", "replace"))
    else:
        br_text = br.decode("utf-8", "replace")
    return {"status": ht.split("\r\n")[0], "elapsed_ms": int((time.time()-t0)*1000),
            "version": next((l.split(":",1)[1].strip() for l in ht.split("\r\n")
                             if l.lower().startswith("x-new-api-version")), None),
            "body_text": br_text, "body_bytes": br}


def show_quotes(s, label):
    """标出所有引号类字符，判断污染形态"""
    marks = []
    for i, ch in enumerate(s):
        if ch in '"\'“”‘’':
            marks.append((i, ch, hex(ord(ch))))
    print(f"  {label} 引号字符统计：")
    if not marks:
        print("    （无）")
        return
    from collections import Counter
    c = Counter(m[1] for m in marks)
    names = {'"': "ASCII 双引号 U+0022", "'": "ASCII 单引号 U+0027",
             "“": "全角左双引号 U+201C", "”": "全角右双引号 U+201D",
             "‘": "全角左单引号 U+2018", "’": "全角右单引号 U+2019"}
    for ch, cnt in c.most_common():
        print(f"    {names.get(ch, ch)}: {cnt} 个")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--channel", default="421")
    ap.add_argument("--model", default="kimi-k3.1-pro")
    ap.add_argument("--out", default="reports/_json_cn_rawbytes.json")
    a = ap.parse_args()
    key = f"{base_key(get_admin_key())}-{a.channel}"

    doc = {"channel": a.channel, "model": a.model, "prompt": PROMPT,
           "at": datetime.now().isoformat(timespec="seconds"), "cases": []}

    # ---- Q2a: prompt_tokens 差值 ----
    print("=" * 104)
    print("Q2a  同一 prompt 在不同 response_format 下的 prompt_tokens（网关注入量）")
    print("=" * 104)
    base_body = {"model": a.model, "messages": [{"role": "user", "content": PROMPT}],
                 "max_tokens": 16, "temperature": 1.0, "stream": False}
    pt = {}
    for label, fmt in (("不传 format", None), ("json_object", JOBJ), ("json_schema", JSCHEMA)):
        b = dict(base_body)
        if fmt:
            b["response_format"] = fmt
        r = raw_call(a.model, key, b)
        try:
            u = json.loads(r["body_text"]).get("usage") or {}
        except Exception:
            u = {}
        pt[label] = u.get("prompt_tokens")
        print(f"  {label:<16} prompt_tokens = {u.get('prompt_tokens')}   (节点 {r['version']})")
    if pt.get("不传 format") is not None:
        for k, v in pt.items():
            if k != "不传 format" and v is not None:
                print(f"    → {k} 相对基线多出 {v - pt['不传 format']} tokens")
    doc["prompt_tokens"] = pt
    print()

    # ---- Q1: 原始字节取证 ----
    for tag, fmt in (("json_object", JOBJ), ("不传 format", None)):
        print("=" * 104)
        print(f"Q1  原始响应体取证 · {tag}")
        print("=" * 104)
        b = dict(base_body)
        b["max_tokens"] = 512
        if fmt:
            b["response_format"] = fmt
        r = raw_call(a.model, key, b)
        print(f"  {r['status']}  {r['elapsed_ms']}ms  节点 {r['version']}")
        try:
            body = json.loads(r["body_text"])
            ch = body.get("choices") or []
            content = (ch[0].get("message") or {}).get("content") if ch else None
            print(f"  content repr : {content!r}")
            show_quotes(content or "", "content")
            # 原始字节中 content 段的十六进制（前 120 字节）
            if content:
                seg = content[:120].encode("utf-8")
                print(f"  content HEX  : {seg.hex()}")
        except Exception as ex:
            print(f"  解析失败 {ex}")
            content = None
        doc["cases"].append({"case": tag, "status": r["status"], "version": r["version"],
                             "elapsed_ms": r["elapsed_ms"], "content": content,
                             "usage": (json.loads(r["body_text"]).get("usage")
                                       if r["body_text"].startswith("{") else None)})
        print()

    # ---- Q3: 流式对比 ----
    print("=" * 104)
    print("Q3  流式 + json_object")
    print("=" * 104)
    b = dict(base_body)
    b.update({"max_tokens": 512, "stream": True, "response_format": JOBJ})
    r = raw_call(a.model, key, b)
    print(f"  {r['status']}  {r['elapsed_ms']}ms  节点 {r['version']}")
    parts, usage = [], {}
    for line in r["body_text"].splitlines():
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
            if d.get("reasoning_content"):
                usage.setdefault("_reason_len", 0)
                usage["_reason_len"] += len(d["reasoning_content"])
        if o.get("usage"):
            usage.update(o["usage"])
    content = "".join(parts)
    print(f"  拼接 content repr : {content!r}")
    show_quotes(content, "流式 content")
    print(f"  usage : {json.dumps(usage, ensure_ascii=False)}")
    try:
        json.loads(content.strip())
        print("  判定 : 合法")
        ok = True
    except Exception as ex:
        print(f"  判定 : 不合法 — {type(ex).__name__}: {ex}")
        ok = False
    doc["cases"].append({"case": "stream+json_object", "status": r["status"],
                         "version": r["version"], "content": content,
                         "usage": usage, "legal": ok})

    json.dump(doc, open(a.out, "w", encoding="utf-8"), ensure_ascii=False, indent=1)
    print(f"\n已落盘 {a.out}")


if __name__ == "__main__":
    main()
