# -*- coding: utf-8 -*-
"""3.8.4 结构化输出 · JSON 格式输出校验 —— 中文值场景（poem/author，3 次采样）
最终版：字节级 dechunk（修正原 str 级切分缺陷）+ 机械判定口径。

判定口径（对齐准入台账）：
  开放取值场景（字段值由模型自由发挥，双端取值本就各不相同）只做机械判定：
  json.loads 成功且为 dict、且含 poem / author 两键 → 合法。不送语义取值裁判。

用法：
  python scripts/json_cn_value_final.py --channel 421 --model kimi-k3.1-pro --samples 3
"""
import argparse, json, os, socket, ssl, sys, time
from datetime import datetime

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from cache_ttl_tier_verify import get_admin_key, base_key, GW_HOST, GW_PORT

PROMPT = ('请以 JSON 对象输出一首中国古诗及其作者，必须且只包含 poem 与 author 两个键，'
          '值均使用中文。形如 {"poem": "……", "author": "……"}。'
          '不要输出任何解释或 Markdown 代码块。')
JOBJ = {"type": "json_object"}


def bytes_dechunk(b):
    """在 bytes 上按字节数切分（原脚本按字符切分，中文多字节会错位）"""
    out, i, n = [], 0, len(b)
    while i < n:
        j = b.find(b"\r\n", i)
        if j < 0:
            out.append(b[i:])
            break
        try:
            size = int(b[i:j].split(b";")[0].strip(), 16)
        except ValueError:
            out.append(b[i:])
            break
        if size == 0:
            break
        out.append(b[j + 2: j + 2 + size])
        i = j + 2 + size + 2
    return b"".join(out)


def call(model, key, prompt, fmt, max_tokens=1024, stream=False, temperature=1.0, timeout=240):
    body = {"model": model, "messages": [{"role": "user", "content": prompt}],
            "max_tokens": max_tokens, "temperature": temperature, "stream": stream}
    if fmt is not None:
        body["response_format"] = fmt
    data = json.dumps(body, ensure_ascii=False).encode("utf-8")
    req = (f"POST /v1/chat/completions HTTP/1.1\r\nHost: {GW_HOST}\r\n"
           f"Content-Type: application/json\r\nContent-Length: {len(data)}\r\n"
           f"Authorization: Bearer {key}\r\nAccept: */*\r\nConnection: close\r\n\r\n"
           ).encode("utf-8") + data
    raw, t0 = b"", time.time()
    try:
        ctx = ssl.create_default_context()
        with socket.create_connection((GW_HOST, GW_PORT), timeout=timeout) as s:
            with ctx.wrap_socket(s, server_hostname=GW_HOST) as ss:
                ss.sendall(req)
                while True:
                    chunk = ss.recv(65536)
                    if not chunk:
                        break
                    raw += chunk
    except Exception as ex:
        return {"error": f"{type(ex).__name__}: {ex}", "ms": int((time.time()-t0)*1000)}

    head, _, payload = raw.partition(b"\r\n\r\n")
    ht = head.decode("latin-1")
    chunked = "transfer-encoding: chunked" in ht.lower()
    buf = bytes_dechunk(payload) if chunked else payload
    text = buf.decode("utf-8", "replace")
    return {"ms": int((time.time()-t0)*1000), "status": ht.split("\r\n")[0],
            "chunked": chunked,
            "version": next((l.split(":", 1)[1].strip() for l in ht.split("\r\n")
                             if l.lower().startswith("x-new-api-version")), None),
            "text": text}


def parse(resp, stream):
    if resp.get("error"):
        return None, None, None, resp["error"]
    try:
        if not stream:
            b = json.loads(resp["text"])
            ch = b.get("choices") or []
            if not ch:
                return None, None, None, "无 choices"
            m = ch[0].get("message") or {}
            return (m.get("content"), b.get("usage"), ch[0].get("finish_reason"), None)
        parts, usage, finish = [], {}, None
        for line in resp["text"].splitlines():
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
                    finish = ch["finish_reason"]
            if o.get("usage"):
                usage.update(o["usage"])
        return "".join(parts), usage, finish, None
    except Exception as ex:
        return None, None, None, f"{type(ex).__name__}: {ex}"


def judge(content, keys=("poem", "author")):
    """机械判定：合法 JSON 对象且含全部必需键。不判取值。"""
    if not isinstance(content, str):
        return False, "无可判定内容"
    try:
        obj = json.loads(content.strip())
    except Exception as ex:
        return False, f"{type(ex).__name__}: {ex}"
    if not isinstance(obj, dict):
        return False, f"顶层非对象（{type(obj).__name__}）"
    miss = [k for k in keys if k not in obj]
    return (not miss), (f"缺键 {miss}" if miss else None)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--channel", default="421")
    ap.add_argument("--model", default="kimi-k3.1-pro")
    ap.add_argument("--samples", type=int, default=3)
    ap.add_argument("--max-tokens", type=int, default=1024)
    ap.add_argument("--out", default=None)
    a = ap.parse_args()
    key = f"{base_key(get_admin_key())}-{a.channel}"

    print("=" * 104)
    print("3.8.4 结构化输出 · JSON 格式输出校验 —— 中文值场景（poem / author）")
    print("=" * 104)
    print(f"渠道 {a.channel} / 模型 {a.model} / 采样 {a.samples} 次 / max_tokens {a.max_tokens}")
    print("判定：json.loads 成对象且含 poem、author 两键 → 合法（不看取值）")
    print()

    doc = {"channel": a.channel, "model": a.model, "prompt": PROMPT,
           "samples": a.samples, "max_tokens": a.max_tokens,
           "at": datetime.now().isoformat(timespec="seconds"), "modes": []}

    for label, fmt in (("官方同款 · response_format=json_object", JOBJ),
                       ("对照 · 不传 response_format", None)):
        for stream in (False, True):
            mode = f"{label} · {'流式' if stream else '非流式'}"
            print("-" * 104)
            print(mode)
            print("-" * 104)
            legal, rows = 0, []
            for i in range(1, a.samples + 1):
                resp = call(a.model, key, PROMPT, fmt, a.max_tokens, stream)
                content, usage, finish, perr = parse(resp, stream)
                ok, err = judge(content) if content is not None else (False, perr)
                legal += 1 if ok else 0
                rt = ((usage or {}).get("completion_tokens_details") or {}).get("reasoning_tokens")
                print(f"  #{i} [{'合法' if ok else '不合法'}]  {resp.get('status')} "
                      f"{resp.get('ms')}ms  finish={finish}  "
                      f"ct={(usage or {}).get('completion_tokens')} reasoning={rt}  "
                      f"节点={resp.get('version')}")
                if ok:
                    print(f"      {content}")
                else:
                    print(f"      ✗ {err}")
                    print(f"      原文 {content!r}")
                rows.append({"i": i, "ok": ok, "err": err, "content": content,
                             "finish": finish, "usage": usage,
                             "version": resp.get("version"), "ms": resp.get("ms")})
            verdict = "PASS" if legal == a.samples else "FAIL"
            print(f"  → 合法 {legal}/{a.samples}   判定 {verdict}")
            print()
            doc["modes"].append({"mode": mode, "fmt": fmt, "stream": stream,
                                 "legal": legal, "n": a.samples,
                                 "pass": legal == a.samples, "rows": rows})

    print("=" * 104)
    print("汇总")
    print("=" * 104)
    for m in doc["modes"]:
        print(f"  {m['mode']:<44} 合法 {m['legal']}/{m['n']}   "
              f"{'PASS' if m['pass'] else 'FAIL'}")

    out = a.out or f"reports/json_cn_value_{a.channel}.json"
    json.dump(doc, open(out, "w", encoding="utf-8"), ensure_ascii=False, indent=1)
    print(f"\n已落盘 {out}")


if __name__ == "__main__":
    main()
