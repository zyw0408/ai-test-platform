# -*- coding: utf-8 -*-
"""
3.8.4 结构化输出能力 · JSON 格式输出校验 —— 中文值场景（poem / author，3 次采样）

判定口径（对齐准入台账）：
  开放取值场景（字段值由模型自由发挥，双端取值本就各不相同）只做**机械判定**：
  输出能否被 json.loads 解析为 dict，且包含 poem / author 两个键。不送语义取值裁判。

用法：
  python scripts/json_cn_value_probe.py --channel 421 --model kimi-k3.1-pro --samples 3
  python scripts/json_cn_value_probe.py --channel 166 --model kimi-k3 --samples 3 --out reports/_json_cn_166.json
"""
import argparse, json, os, socket, ssl, sys, time
from datetime import datetime

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from cache_ttl_tier_verify import get_admin_key, base_key

GW_HOST = "pinducloud.com.cn"
GW_PORT = 443
TIMEOUT = 180

PROMPT = (
    "请以 JSON 对象输出一首中国古诗及其作者，"
    "必须且只包含 poem 与 author 两个键，值均使用中文。"
    "形如 {\"poem\": \"……\", \"author\": \"……\"}。不要输出任何解释或 Markdown 代码块。"
)


def do_request(model, key, prompt, response_format, timeout=TIMEOUT):
    body = {
        "model": model,
        "messages": [{"role": "user", "content": prompt}],
        "max_tokens": 512,
        "temperature": 1.0,
        "stream": False,
    }
    if response_format is not None:
        body["response_format"] = response_format
    data = json.dumps(body, ensure_ascii=False).encode("utf-8")
    req = (f"POST /v1/chat/completions HTTP/1.1\r\nHost: {GW_HOST}\r\n"
           f"Content-Type: application/json\r\nContent-Length: {len(data)}\r\n"
           f"Authorization: Bearer {key}\r\nAccept: */*\r\n"
           f"Connection: close\r\n\r\n").encode("utf-8") + data

    t0 = time.time()
    raw = b""
    try:
        ctx = ssl.create_default_context()
        with socket.create_connection((GW_HOST, GW_PORT), timeout=timeout) as s:
            with ctx.wrap_socket(s, server_hostname=GW_HOST) as ss:
                ss.sendall(req)
                while True:
                    buf = ss.recv(65536)
                    if not buf:
                        break
                    raw += buf
    except Exception as ex:
        return {"error": f"{type(ex).__name__}: {ex}", "elapsed_ms": int((time.time()-t0)*1000)}

    elapsed = int((time.time() - t0) * 1000)
    head, _, body_raw = raw.partition(b"\r\n\r\n")
    ht = head.decode("latin-1")
    status = ht.split("\r\n")[0] if ht else ""
    txt = body_raw.decode("utf-8", "replace")
    if "chunked" in ht.lower():
        from cache_ttl_tier_verify import dechunk
        txt = dechunk(txt)

    out = {"status_line": status, "elapsed_ms": elapsed,
           "version": next((l.split(":", 1)[1].strip() for l in ht.split("\r\n")
                            if l.lower().startswith("x-new-api-version")), None),
           "raw_head": ht, "body_raw": txt}
    try:
        out["body"] = json.loads(txt)
    except Exception:
        out["body"] = None
    return out


def judge(resp, require_keys=("poem", "author")):
    """机械判定：能否 json.loads 成 dict，且含全部必需键。只看合法性，不看取值。"""
    r = {"legal": False, "missing": [], "parse_error": None, "content": None}
    if resp.get("error"):
        r["parse_error"] = "请求失败：" + resp["error"]
        return r
    body = resp.get("body")
    if body is None:
        r["parse_error"] = "响应体不是合法 JSON（外层）"
        return r
    # 取模型输出文本
    content = None
    if isinstance(body, dict):
        ch = body.get("choices")
        if isinstance(ch, list) and ch:
            content = ((ch[0].get("message") or {}).get("content"))
        if content is None and isinstance(body.get("error"), dict):
            r["parse_error"] = "网关错误：" + json.dumps(body["error"], ensure_ascii=False)[:200]
            return r
    r["content"] = content
    if not isinstance(content, str):
        r["parse_error"] = "无法取到模型输出文本"
        return r
    s = content.strip()
    # 去掉可能包裹的 Markdown 代码块（这一步只用于诊断，是否合法由严格解析决定）
    t = s
    if t.startswith("```"):
        t = t.split("```")[1] if len(t.split("```")) > 1 else t
        if t.lstrip().lower().startswith("json"):
            t = t.lstrip()[4:]
        t = t.strip()
    try:
        obj = json.loads(t)
    except Exception as ex:
        r["parse_error"] = f"{type(ex).__name__}: {ex}"
        return r
    if not isinstance(obj, dict):
        r["parse_error"] = f"顶层不是 JSON 对象（是 {type(obj).__name__}）"
        return r
    r["obj"] = obj
    miss = [k for k in require_keys if k not in obj]
    r["missing"] = miss
    r["legal"] = not miss
    return r


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--channel", required=True)
    ap.add_argument("--model", required=True)
    ap.add_argument("--samples", type=int, default=3)
    ap.add_argument("--with-format", action="store_true",
                    help="附带 response_format={'type':'json_object'}")
    ap.add_argument("--out", default=None)
    args = ap.parse_args()

    key = f"{base_key(get_admin_key())}-{args.channel}"
    rf = {"type": "json_object"} if args.with_format else None

    print("=" * 96)
    print(f"3.8.4 结构化输出 · JSON 格式输出校验（中文值 poem/author，{args.samples} 次采样）")
    print("=" * 96)
    print(f"渠道 {args.channel} / 模型 {args.model} / response_format "
          f"{json.dumps(rf, ensure_ascii=False) if rf else '不传'}")
    print(f"判定：json.loads 成 dict 且含 poem、author 两键 → 合法（不看取值）")
    print()

    rows, legal_n = [], 0
    for i in range(1, args.samples + 1):
        resp = do_request(args.model, key, PROMPT, rf)
        j = judge(resp)
        legal_n += 1 if j["legal"] else 0
        rows.append({"sample": i, "judge": j, "resp": resp})
        flag = "合法" if j["legal"] else "不合法"
        print(f"  采样 {i}  [{flag}]  {resp.get('status_line')}  "
              f"{resp.get('elapsed_ms')}ms  节点 {resp.get('version')}")
        if j["legal"]:
            print(f"      {json.dumps(j['obj'], ensure_ascii=False)}")
        else:
            if j["parse_error"]:
                print(f"      解析失败：{j['parse_error']}")
            if j["missing"]:
                print(f"      缺键：{j['missing']}")
            c = (j.get("content") or "")
            print(f"      原文：{c[:220]!r}")
        print()

    print("-" * 96)
    print(f"结果：合法 {legal_n}/{args.samples}")
    if legal_n == args.samples:
        print("判定：PASS（全部采样合法）")
    else:
        print(f"判定：FAIL（合法 JSON 采样未达标，仅 {legal_n}/{args.samples}）")

    if args.out:
        doc = {"channel": args.channel, "model": args.model,
               "prompt": PROMPT, "response_format": rf,
               "samples": args.samples, "legal": legal_n,
               "pass": legal_n == args.samples,
               "at": datetime.now().isoformat(timespec="seconds"),
               "rows": [{k: v for k, v in r.items()} for r in rows]}
        json.dump(doc, open(args.out, "w", encoding="utf-8"), ensure_ascii=False, indent=1)
        print(f"已落盘：{args.out}")


if __name__ == "__main__":
    main()
