# -*- coding: utf-8 -*-
"""3.8.4 中文值场景 · 根因定位补充探针

P1 英文值 + json_object       → 排除「中文编码」因素
P2 中文值 + json_object 但要求极简输出 → 看是否与输出长度相关
P3 纯 JSON 字面量复用（few-shot） + json_object → 看模型是否被引导
P4 中文值 + json_object，记录每个采样原始 content 的字节，检查引号替换规律
"""
import argparse, json, os, sys
from datetime import datetime

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from cache_ttl_tier_verify import get_admin_key, base_key
from json_cn_value_probe import do_request

EN_PROMPT = ('Return a JSON object with exactly two keys: "poem" and "author". '
             'poem = "Twinkle twinkle little star", author = "Jane Taylor". '
             'Output only the JSON object, no explanation, no Markdown fences.')
CN_PROMPT_MIN = ('以 JSON 输出：{"poem":"<一句五言诗>","author":"<作者>"}。只输出该 JSON，不加任何其他文字。')
CN_FEWSHOT = ('示例：{"poem":"白日依山尽","author":"王之涣"}\n请按同样格式输出另一首唐诗。只输出 JSON。')

JOBJ = {"type": "json_object"}


def collect(name, model, key, prompt, fmt, n):
    print("=" * 100)
    print(f"{name}   n={n}")
    print("=" * 100)
    legal, rows = 0, []
    for i in range(1, n + 1):
        resp = do_request(model, key, prompt, fmt)
        body = resp.get("body") or {}
        ch = body.get("choices") or []
        content = ((ch[0].get("message") or {}).get("content")) if ch else None
        us = body.get("usage") or {}
        ok, err, miss = False, None, []
        obj = None
        if isinstance(content, str):
            try:
                obj = json.loads(content.strip())
                if isinstance(obj, dict):
                    miss = [k for k in ("poem", "author") if k not in obj]
                    ok = not miss
                else:
                    err = f"顶层非对象 {type(obj).__name__}"
            except Exception as ex:
                err = f"{type(ex).__name__}: {ex}"
        else:
            err = "无输出文本"
        legal += 1 if ok else 0
        rows.append({"i": i, "ok": ok, "content": content, "obj": obj,
                     "err": err, "miss": miss,
                     "pt": us.get("prompt_tokens"), "ct": us.get("completion_tokens")})
        print(f"  #{i:<2} [{'合法' if ok else '不合法'}] pt={us.get('prompt_tokens')} "
              f"ct={us.get('completion_tokens')}" + ("" if ok else f"  ✗ {err or '缺键 '+str(miss)}"))
        print(f"      {content!r}")
    print(f"  → 合法 {legal}/{n}\n")
    return {"name": name, "prompt": prompt, "fmt": fmt, "n": n, "legal": legal, "rows": rows}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--channel", default="421")
    ap.add_argument("--model", default="kimi-k3.1-pro")
    ap.add_argument("--n", type=int, default=5)
    ap.add_argument("--out", default="reports/_json_cn_rootcause.json")
    a = ap.parse_args()
    key = f"{base_key(get_admin_key())}-{a.channel}"

    groups = [
        collect("P1 英文值 + json_object", a.model, key, EN_PROMPT, JOBJ, a.n),
        collect("P2 英文值 + 不传 response_format", a.model, key, EN_PROMPT, None, a.n),
        collect("P3 中文值(极简提示) + json_object", a.model, key, CN_PROMPT_MIN, JOBJ, a.n),
        collect("P4 中文值(few-shot) + json_object", a.model, key, CN_FEWSHOT, JOBJ, a.n),
        collect("P5 中文值(few-shot) + 不传 response_format", a.model, key, CN_FEWSHOT, None, a.n),
    ]
    print("=" * 100)
    for g in groups:
        print(f"{g['name']:<40} 合法 {g['legal']}/{g['n']}")

    json.dump({"channel": a.channel, "model": a.model,
               "at": datetime.now().isoformat(timespec="seconds"), "groups": groups},
              open(a.out, "w", encoding="utf-8"), ensure_ascii=False, indent=1)
    print(f"\n已落盘 {a.out}")


if __name__ == "__main__":
    main()
