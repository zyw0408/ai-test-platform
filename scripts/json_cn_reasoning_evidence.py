# -*- coding: utf-8 -*-
"""3.8.4 中文值场景 · 决定性证据：content 与 reasoning_content 的关系

对同一请求 + 相同参数，对比：
  - message.content            模型"输出"（应只含 JSON）
  - message.reasoning_content  思考块（应独立）
判断 content 是否被塞进了思考文本（包含 / 前缀 / 完全相等 / 尾部残留）。
"""
import argparse, json, os, sys
from datetime import datetime

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from cache_ttl_tier_verify import get_admin_key, base_key
from json_cn_hypothesis_probe import call, PROMPT, JOBJ


def rel(a, b):
    """content(a) 与 reasoning(b) 的关系"""
    if not a or not b:
        return "一方为空"
    if a == b:
        return "完全相同"
    if a in b:
        return "content 是 reasoning 的子串"
    if b in a:
        return "content 完整包含 reasoning"
    # 找最长公共前缀
    k = 0
    for x, y in zip(a, b):
        if x != y:
            break
        k += 1
    if k > 20:
        return f"共享 {k} 字符前缀"
    return "无明显包含关系"


def one(model, key, fmt, mt, thinking=None):
    resp = call(model, key, PROMPT, fmt, mt, thinking)
    b = resp.get("body") or {}
    ch = b.get("choices") or []
    if not ch:
        return {"error": (b.get("error") or {}).get("message") or resp.get("error") or "无 choices"}
    m = ch[0].get("message") or {}
    content = m.get("content")
    reason = m.get("reasoning_content") or m.get("reasoning") or m.get("thinking")
    ok, err = False, None
    if isinstance(content, str):
        try:
            o = json.loads(content.strip())
            if isinstance(o, dict):
                miss = [k for k in ("poem", "author") if k not in o]
                ok = not miss
                if miss:
                    err = f"缺键 {miss}"
        except Exception as ex:
            err = f"{type(ex).__name__}: {ex}"
    else:
        err = "content 非字符串"
    return {"ok": ok, "err": err,
            "content_len": len(content or ""), "reason_len": len(reason or ""),
            "relation": rel(content or "", reason or ""),
            "content_head": (content or "")[:180],
            "reason_head": (reason or "")[:180],
            "finish": ch[0].get("finish_reason"),
            "usage": b.get("usage"),
            "version": resp.get("version")}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--channel", default="421")
    ap.add_argument("--model", default="kimi-k3.1-pro")
    ap.add_argument("--out", default="reports/_json_cn_reasoning_evidence.json")
    a = ap.parse_args()
    key = f"{base_key(get_admin_key())}-{a.channel}"

    cases = [
        ("传 json_object / max_tokens=2048", JOBJ, 2048, None),
        ("不传 format / max_tokens=2048", None, 2048, None),
        ("传 json_object / max_tokens=4096", JOBJ, 4096, None),
        ("传 json_object / disabled / temp0.6", JOBJ, 2048, {"type": "disabled"}),
    ]
    out = []
    for name, fmt, mt, th in cases:
        print("=" * 104)
        print(name)
        print("=" * 104)
        r = one(a.model, key, fmt, mt, th) if th is None else \
            _with_temp(model=a.model, key=key, fmt=fmt, mt=mt)
        out.append({"case": name, "fmt": fmt, "max_tokens": mt, "result": r})
        if r.get("error"):
            print(f"  ✗ {r['error']}\n")
            continue
        print(f"  content 长度 {r['content_len']}  /  reasoning_content 长度 {r['reason_len']}")
        print(f"  二者关系 : {r['relation']}")
        print(f"  finish    : {r['finish']}")
        print(f"  判定      : {'合法' if r['ok'] else '不合法 — ' + str(r['err'])}")
        print(f"  content   : {r['content_head']!r}")
        print(f"  reasoning : {r['reason_head']!r}")
        print()

    json.dump({"channel": a.channel, "model": a.model, "prompt": PROMPT,
               "at": datetime.now().isoformat(timespec="seconds"), "cases": out},
              open(a.out, "w", encoding="utf-8"), ensure_ascii=False, indent=1)
    print(f"已落盘 {a.out}")


def _with_temp(model, key, fmt, mt):
    """thinking=disabled 要求 temperature=0.6（Kimi K3 校验）"""
    resp = call(model, key, PROMPT, {**fmt} if fmt else None, mt,
                {"type": "disabled"}, temperature=0.6)
    b = resp.get("body") or {}
    ch = b.get("choices") or []
    if not ch:
        return {"error": (b.get("error") or {}).get("message") or resp.get("error") or "无 choices"}
    m = ch[0].get("message") or {}
    content = m.get("content")
    reason = m.get("reasoning_content") or m.get("reasoning")
    ok, err = False, None
    if isinstance(content, str):
        try:
            o = json.loads(content.strip())
            if isinstance(o, dict):
                miss = [k for k in ("poem", "author") if k not in o]
                ok = not miss
                if miss:
                    err = f"缺键 {miss}"
        except Exception as ex:
            err = f"{type(ex).__name__}: {ex}"
    return {"ok": ok, "err": err, "content_len": len(content or ""),
            "reason_len": len(reason or ""), "relation": rel(content or "", reason or ""),
            "content_head": (content or "")[:180], "reason_head": (reason or "")[:180],
            "finish": ch[0].get("finish_reason"), "usage": b.get("usage"),
            "version": resp.get("version")}


if __name__ == "__main__":
    main()
