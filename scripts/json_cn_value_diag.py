# -*- coding: utf-8 -*-
"""
3.8.4 结构化输出 · 中文值场景（poem/author）多组对照诊断

组别：
  A 不传 response_format（基线）
  B response_format={"type":"json_object"}
  C response_format={"type":"json_schema", strict json_schema}
  D 不传 response_format + 提示词加 nonce（验是否与固定提示词缓存相关）

判定：机械口径 —— json.loads 成 dict 且含 poem、author 两键即合法，不看取值。
"""
import argparse, json, os, sys, time
from datetime import datetime

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from cache_ttl_tier_verify import get_admin_key, base_key
from json_cn_value_probe import do_request, PROMPT

SCHEMA_FMT = {
    "type": "json_schema",
    "json_schema": {
        "name": "poem_obj",
        "strict": True,
        "schema": {
            "type": "object",
            "properties": {"poem": {"type": "string"}, "author": {"type": "string"}},
            "required": ["poem", "author"],
            "additionalProperties": False,
        },
    },
}
JOBJ_FMT = {"type": "json_object"}


def judge(resp):
    r = {"legal": False, "missing": [], "parse_error": None, "content": None}
    if resp.get("error"):
        r["parse_error"] = "请求失败：" + resp["error"]
        return r
    body = resp.get("body")
    if not isinstance(body, dict):
        r["parse_error"] = "外层不是 JSON"
        return r
    ch = body.get("choices")
    content = ((ch[0].get("message") or {}).get("content")) if isinstance(ch, list) and ch else None
    r["content"] = content
    r["usage"] = body.get("usage")
    if not isinstance(content, str):
        if isinstance(body.get("error"), dict):
            r["parse_error"] = "网关错误：" + json.dumps(body["error"], ensure_ascii=False)[:160]
        else:
            r["parse_error"] = "取不到输出文本"
        return r
    try:
        obj = json.loads(content.strip())
    except Exception as ex:
        r["parse_error"] = f"{type(ex).__name__}: {ex}"
        return r
    if not isinstance(obj, dict):
        r["parse_error"] = f"顶层非对象（{type(obj).__name__}）"
        return r
    r["obj"] = obj
    r["missing"] = [k for k in ("poem", "author") if k not in obj]
    r["legal"] = not r["missing"]
    return r


def run_group(name, model, key, fmt, n, prompt_fn, other=None):
    print("=" * 100)
    print(f"{name}   n={n}")
    print("=" * 100)
    legal, rows = 0, []
    for i in range(1, n + 1):
        p = prompt_fn(i)
        resp = do_request(model, key, p, fmt)
        j = judge(resp)
        legal += 1 if j["legal"] else 0
        rows.append({"i": i, "judge": j, "resp": {k: resp.get(k) for k in
                                                   ("status_line", "elapsed_ms", "version", "error")}})
        tag = "合法" if j["legal"] else "不合法"
        us = j.get("usage") or {}
        cached = (us.get("prompt_tokens_details") or {}).get("cached_tokens")
        print(f"  #{i:<2} [{tag}] {resp.get('status_line')} {resp.get('elapsed_ms')}ms "
              f"pt={us.get('prompt_tokens')} ct={us.get('completion_tokens')} cached={cached}")
        if j["legal"]:
            print(f"      {json.dumps(j['obj'], ensure_ascii=False)}")
        else:
            if j["parse_error"]:
                print(f"      ✗ {j['parse_error']}")
            if j["missing"]:
                print(f"      ✗ 缺键 {j['missing']}")
            print(f"      原文 {j['content']!r}")
    print(f"  → 合法 {legal}/{n}\n")
    return {"group": name, "n": n, "legal": legal, "rows": rows}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--channel", required=True)
    ap.add_argument("--model", required=True)
    ap.add_argument("--n", type=int, default=6)
    ap.add_argument("--out", default=None)
    args = ap.parse_args()
    key = f"{base_key(get_admin_key())}-{args.channel}"

    plain = lambda i: PROMPT
    nonce = lambda i: f"[测次 {datetime.now().strftime('%H%M%S')}-{i}] " + PROMPT

    out = []
    print(f"渠道 {args.channel} / 模型 {args.model}\n")
    out.append(run_group("A 基线 · 不传 response_format", args.model, key, None, args.n, plain))
    out.append(run_group("B response_format=json_object（官方同款）", args.model, key, JOBJ_FMT, args.n, plain))
    out.append(run_group("C response_format=json_schema(strict)", args.model, key, SCHEMA_FMT, args.n, plain))
    out.append(run_group("D 不传 response_format + 每轮 nonce", args.model, key, None, args.n, nonce))
    out.append(run_group("E json_object + 每轮 nonce", args.model, key, JOBJ_FMT, args.n, nonce))

    print("=" * 100)
    for g in out:
        print(f"{g['group']:<48} 合法 {g['legal']}/{g['n']}  "
              f"({'PASS' if g['legal'] == g['n'] else 'FAIL'})")

    if args.out:
        json.dump({"channel": args.channel, "model": args.model,
                   "prompt": PROMPT, "at": datetime.now().isoformat(timespec="seconds"),
                   "groups": out},
                  open(args.out, "w", encoding="utf-8"), ensure_ascii=False, indent=1)
        print(f"\n已落盘 {args.out}")


if __name__ == "__main__":
    main()
