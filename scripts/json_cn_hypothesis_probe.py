# -*- coding: utf-8 -*-
"""3.8.4 中文值场景 · 假设验证：response_format 触发思考块泄漏 + max_tokens 截断

假设 H：传入 response_format 时，上游把 thinking（reasoning）内容直接写进
        message.content，导致「JSON 未闭合 / 缺键 / 思考文字外泄」；
        同时思考占用 max_tokens 预算，长思考直接撞上限 512 被截断。

验证矩阵（每组 4 采样）：
  V1 json_object + max_tokens=512 + thinking 不传         （复现原问题）
  V2 json_object + max_tokens=2048 + thinking 不传
  V3 json_object + max_tokens=2048 + thinking=disabled
  V4 不传 format + max_tokens=2048 + thinking 不传        （基线对照）
并检查 message 对象里除 content 外是否有 reasoning_content / reasoning 字段。
"""
import argparse, json, os, sys
from datetime import datetime

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from cache_ttl_tier_verify import get_admin_key, base_key, GW_HOST, GW_PORT
import ssl, socket, time

PROMPT = ('请以 JSON 对象输出一首中国古诗及其作者，必须且只包含 poem 与 author 两个键，'
          '值均使用中文。形如 {"poem": "……", "author": "……"}。不要输出任何解释或 Markdown 代码块。')
JOBJ = {"type": "json_object"}


def call(model, key, prompt, fmt, max_tokens, thinking=None, timeout=240, temperature=1.0):
    body = {"model": model, "messages": [{"role": "user", "content": prompt}],
            "max_tokens": max_tokens, "temperature": temperature, "stream": False}
    if fmt is not None:
        body["response_format"] = fmt
    if thinking is not None:
        body["thinking"] = thinking
    data = json.dumps(body, ensure_ascii=False).encode()
    req = (f"POST /v1/chat/completions HTTP/1.1\r\nHost: {GW_HOST}\r\n"
           f"Content-Type: application/json\r\nContent-Length: {len(data)}\r\n"
           f"Authorization: Bearer {key}\r\nAccept: */*\r\nConnection: close\r\n\r\n"
           ).encode() + data
    t0 = time.time()
    raw = b""
    try:
        ctx = ssl.create_default_context()
        with socket.create_connection((GW_HOST, GW_PORT), timeout=timeout) as s:
            with ctx.wrap_socket(s, server_hostname=GW_HOST) as ss:
                ss.sendall(req)
                while True:
                    b = ss.recv(65536)
                    if not b:
                        break
                    raw += b
    except Exception as ex:
        return {"error": f"{type(ex).__name__}: {ex}"}
    head, _, br = raw.partition(b"\r\n\r\n")
    txt = br.decode("utf-8", "replace")
    if "chunked" in head.decode("latin-1").lower():
        from cache_ttl_tier_verify import dechunk
        txt = dechunk(txt)
    out = {"elapsed_ms": int((time.time()-t0)*1000),
           "status": head.decode("latin-1").split("\r\n")[0],
           "version": next((l.split(":",1)[1].strip() for l in head.decode("latin-1").split("\r\n")
                            if l.lower().startswith("x-new-api-version")), None),
           "request_body": body}
    try:
        out["body"] = json.loads(txt)
    except Exception:
        out["body"] = None
        out["raw"] = txt[:400]
    return out


def inspect(resp):
    r = {"ok": False, "err": None, "content": None, "msg_keys": None,
         "reasoning": None, "finish": None, "usage": None}
    b = resp.get("body")
    if not isinstance(b, dict):
        r["err"] = resp.get("error") or "外层非 JSON: " + str(resp.get("raw"))[:120]
        return r
    ch = b.get("choices") or []
    if not ch:
        r["err"] = "无 choices: " + json.dumps(b, ensure_ascii=False)[:160]
        return r
    msg = ch[0].get("message") or {}
    r["msg_keys"] = sorted(msg.keys())
    r["finish"] = ch[0].get("finish_reason")
    r["usage"] = b.get("usage")
    content = msg.get("content")
    r["content"] = content
    for k in ("reasoning_content", "reasoning", "thinking"):
        if msg.get(k):
            r["reasoning"] = {k: str(msg[k])[:200]}
            break
    if not isinstance(content, str):
        r["err"] = "content 非字符串"
        return r
    try:
        obj = json.loads(content.strip())
        if isinstance(obj, dict):
            miss = [k for k in ("poem", "author") if k not in obj]
            r["ok"] = not miss
            if miss:
                r["err"] = f"缺键 {miss}"
            else:
                r["obj"] = obj
        else:
            r["err"] = f"顶层非对象 {type(obj).__name__}"
    except Exception as ex:
        r["err"] = f"{type(ex).__name__}: {ex}"
    return r


def group(name, model, key, fmt, mt, thinking, n):
    print("=" * 104)
    print(f"{name}")
    print(f"  response_format={json.dumps(fmt, ensure_ascii=False) if fmt else '不传'}  "
          f"max_tokens={mt}  thinking={thinking}")
    print("=" * 104)
    legal, rows = 0, []
    for i in range(1, n + 1):
        resp = call(model, key, PROMPT, fmt, mt, thinking)
        j = inspect(resp)
        legal += 1 if j["ok"] else 0
        us = j["usage"] or {}
        rows.append({"i": i, "judge": {k: v for k, v in j.items() if k != "obj"},
                     "obj": j.get("obj"), "status": resp.get("status"),
                     "elapsed_ms": resp.get("elapsed_ms"), "version": resp.get("version")})
        print(f"  #{i} [{'合法' if j['ok'] else '不合法'}] finish={j['finish']} "
              f"pt={us.get('prompt_tokens')} ct={us.get('completion_tokens')} "
              f"reasoning_field={j['reasoning'] is not None}")
        print(f"     message keys = {j['msg_keys']}")
        if j["ok"]:
            print(f"     {json.dumps(j['obj'], ensure_ascii=False)}")
        else:
            print(f"     ✗ {j['err']}")
            print(f"     原文 {j['content']!r}"[:700])
    print(f"  → 合法 {legal}/{n}\n")
    return {"name": name, "fmt": fmt, "max_tokens": mt, "thinking": thinking,
            "n": n, "legal": legal, "rows": rows}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--channel", default="421")
    ap.add_argument("--model", default="kimi-k3.1-pro")
    ap.add_argument("--n", type=int, default=4)
    ap.add_argument("--out", default="reports/_json_cn_hypothesis.json")
    a = ap.parse_args()
    key = f"{base_key(get_admin_key())}-{a.channel}"

    gs = [
        group("V1 json_object + 512 + thinking 不传（复现原问题）", a.model, key, JOBJ, 512, None, a.n),
        group("V2 json_object + 2048 + thinking 不传", a.model, key, JOBJ, 2048, None, a.n),
        group("V3 json_object + 2048 + thinking=disabled", a.model, key, JOBJ, 2048, {"type": "disabled"}, a.n),
        group("V4 不传 format + 2048 + thinking 不传（基线）", a.model, key, None, 2048, None, a.n),
    ]
    print("=" * 104)
    for g in gs:
        print(f"{g['name']:<52} 合法 {g['legal']}/{g['n']}")

    json.dump({"channel": a.channel, "model": a.model, "prompt": PROMPT,
               "at": datetime.now().isoformat(timespec="seconds"), "groups": gs},
              open(a.out, "w", encoding="utf-8"), ensure_ascii=False, indent=1)
    print(f"\n已落盘 {a.out}")


if __name__ == "__main__":
    main()
