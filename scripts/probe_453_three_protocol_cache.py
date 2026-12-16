# -*- coding: utf-8 -*-
"""三协议缓存对照探针 —— 渠道 453 / kimi-k3.1-pro

回答两个问题：
  1) 同一前缀在 chat / messages / responses 三个协议上，隐式前缀缓存能否命中、
     命中字段长什么样、有没有写入侧读数；
  2) 火山显式缓存字段（caching.type / expire_at / previous_response_id）
     塞进 chat / messages 会怎样（报错 / 静默丢弃 / 意外生效）。

背景：火山官方只在 **Responses API** 提供显式缓存契约，Chat 与 Messages 语义上
只有隐式缓存。因此"三协议都支持 1h"是不成立的命题，本探针把它测成事实对照。

用例（共 10 次请求）：
  chat      C1 冷写(带 system 前缀) / C2 同前缀重放 / C3 塞 caching 字段探测
  messages  M1 冷写(system 带 cache_control) / M2 重放 / M3 塞 caching 字段探测
  responses E1 冷写(caching=enabled + expire_at=now+3600) / E2 previous_response_id 续接
            E3 同前缀重放(不带任何缓存字段) / E4 expire_at 越界(now+700000) 负向

用法：
  python scripts/probe_453_three_protocol_cache.py --channel 453 --model kimi-k3.1-pro
"""
import argparse
import json
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
sys.stdout.reconfigure(encoding="utf-8")

import pindu_cache_write_test as T  # noqa: E402

USER_TEXT = "Reply with exactly CACHE_READY."
SECOND_TEXT = "Now reply with exactly SECOND_TURN."


# ------------------------------------------------------------------ 请求构造
def post(proto, payload, key):
    if proto == "messages":
        url = "%s/v1/messages" % T.GATEWAY
        h = {"Content-Type": "application/json",
             "x-api-key": "__KEY__",
             "anthropic-version": "2023-06-01"}
    elif proto == "responses":
        url = "%s/v1/responses" % T.GATEWAY
        h = {"Content-Type": "application/json", "Authorization": "Bearer __KEY__"}
    else:
        url = "%s/v1/chat/completions" % T.GATEWAY
        h = {"Content-Type": "application/json", "Authorization": "Bearer __KEY__"}
    return T.send(url, h, payload, key)


def body_cold(proto, model, prefix, max_out, explicit=None):
    """冷写：前缀进 system 位（messages 挂 cache_control，另两个靠隐式门槛）。"""
    if proto == "messages":
        b = {"model": model,
             "system": [{"type": "text", "text": prefix,
                         "cache_control": {"type": "ephemeral"}}],
             "messages": [{"role": "user", "content": USER_TEXT}],
             "max_tokens": max_out}
    elif proto == "responses":
        b = {"model": model,
             "input": [{"role": "system", "content": prefix},
                       {"role": "user", "content": USER_TEXT}],
             "max_output_tokens": max_out}
    else:
        b = {"model": model,
             "messages": [{"role": "system", "content": prefix},
                          {"role": "user", "content": USER_TEXT}],
             "max_completion_tokens": max_out}
    if explicit:
        b.update(explicit)
    return b


def body_replay(proto, model, prefix, max_out):
    return body_cold(proto, model, prefix, max_out)


def body_second(proto, model, max_out):
    if proto == "messages":
        return {"model": model,
                "messages": [{"role": "user", "content": SECOND_TEXT}],
                "max_tokens": max_out}
    if proto == "responses":
        return {"model": model,
                "input": [{"role": "user", "content": SECOND_TEXT}],
                "max_output_tokens": max_out}
    return {"model": model,
            "messages": [{"role": "user", "content": SECOND_TEXT}],
            "max_completion_tokens": max_out}


# ------------------------------------------------------------------ 解析
def view(proto, res):
    p = res.get("parsed") or {}
    u = (p.get("usage") or {}) if isinstance(p, dict) else {}
    if proto == "chat":
        det = u.get("prompt_tokens_details") or {}
        in_tok, cached, write = u.get("prompt_tokens"), det.get("cached_tokens"), \
            det.get("cache_creation_input_tokens")
    elif proto == "messages":
        in_tok, cached, write = u.get("input_tokens"), u.get("cache_read_input_tokens"), \
            u.get("cache_creation_input_tokens")
    else:
        det = u.get("input_tokens_details") or {}
        in_tok, cached, write = u.get("input_tokens"), det.get("cached_tokens"), \
            det.get("cache_creation_input_tokens")
    echo = p.get("caching") if isinstance(p, dict) else None
    err = p.get("error") if isinstance(p, dict) else None
    return {
        "http": res.get("status_code"),
        "id": p.get("id") if isinstance(p, dict) else None,
        "expire_at": p.get("expire_at") if isinstance(p, dict) else None,
        "caching_echo": echo.get("type") if isinstance(echo, dict) else echo,
        "input": in_tok, "cached": cached, "write": write,
        "error_code": err.get("code") if isinstance(err, dict) else None,
        "error_msg": (err.get("message") if isinstance(err, dict) else None)
                     or res.get("error"),
        "elapsed_ms": res.get("elapsed_ms"),
        "raw_head": (res.get("raw") or "")[:500],
    }


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--channel", default="453")
    ap.add_argument("--model", default="kimi-k3.1-pro")
    ap.add_argument("--prefix-tokens", type=int, default=1200)
    ap.add_argument("--max-out", type=int, default=32)
    ap.add_argument("--gap", type=float, default=0.25, help="同协议两次请求间隔秒")
    ap.add_argument("--out", default="reports/_probe_453_three_protocols.json")
    a = ap.parse_args()

    T.MODEL = a.model
    key = T.pinned_key(T.get_relay_key(), a.channel)
    now = int(time.time())
    expire_1h = now + 3600

    rows = []

    def show(proto, tag, v, note=""):
        rows.append({"proto": proto, "case": tag, "note": note, **v})
        print("%-9s %-3s %-5s %-7s %-9s %-8s %-8s %-7s %-22s %s" % (
            proto, tag, v["http"], (v["id"] or "-")[:7] if v["id"] else "-",
            v["expire_at"] or "-", v["input"], v["cached"], v["write"],
            (v["caching_echo"] or "-") if v["http"] == 200 else
            (v["error_code"] or v["error_msg"] or "-")[:22], note))

    print("=" * 138)
    print("渠道 %s / %s —— 三协议缓存对照  (now=%d, expire_1h=%d, prefix≈%d tok)"
          % (a.channel, a.model, now, expire_1h, a.prefix_tokens))
    print("=" * 138)
    print("%-9s %-3s %-5s %-7s %-9s %-8s %-8s %-7s %-22s %s" % (
        "协议", "用例", "HTTP", "id", "expire_at", "input", "cached", "write", "caching/error", "备注"))
    print("-" * 138)

    # ---------------- chat ----------------
    px_c = T.make_prefix("CHAT-453-%d" % now, seed=None, target_tokens=a.prefix_tokens)
    c1 = post("chat", body_cold("chat", a.model, px_c, a.max_out), key)
    v = view("chat", c1); show("chat", "C1", v, "冷写，无缓存字段")
    time.sleep(a.gap)
    c2 = post("chat", body_replay("chat", a.model, px_c, a.max_out), key)
    v = view("chat", c2); show("chat", "C2", v, "同前缀重放 → 看隐式命中")
    time.sleep(a.gap)
    inj = {"caching": {"type": "enabled"}, "store": True, "expire_at": expire_1h}
    c3 = post("chat", body_cold("chat", a.model, px_c, a.max_out, inj), key)
    v = view("chat", c3); show("chat", "C3", v, "塞 caching.type=enabled + expire_at")

    # ---------------- messages ----------------
    time.sleep(a.gap)
    px_m = T.make_prefix("MSG-453-%d" % now, seed=None, target_tokens=a.prefix_tokens)
    m1 = post("messages", body_cold("messages", a.model, px_m, a.max_out), key)
    v = view("messages", m1); show("messages", "M1", v, "冷写，system 挂 cache_control")
    time.sleep(a.gap)
    m2 = post("messages", body_replay("messages", a.model, px_m, a.max_out), key)
    v = view("messages", m2); show("messages", "M2", v, "重放 → 看 cache_read")
    time.sleep(a.gap)
    m3 = post("messages", body_cold("messages", a.model, px_m, a.max_out, inj), key)
    v = view("messages", m3); show("messages", "M3", v, "塞 caching.type=enabled + expire_at")

    # ---------------- responses ----------------
    time.sleep(a.gap)
    px_r = T.make_prefix("RESP-453-%d" % now, seed=None, target_tokens=a.prefix_tokens)
    e1b = body_cold("responses", a.model, px_r, a.max_out, inj)
    e1 = post("responses", e1b, key)
    v1 = view("responses", e1); show("responses", "E1", v1, "冷写 + caching=enabled + expire_at=+1h")
    rid = v1["id"]
    if rid and v1["http"] == 200:
        time.sleep(a.gap)
        e2b = body_second("responses", a.model, a.max_out)
        e2b.update({"store": True, "caching": {"type": "enabled"},
                    "previous_response_id": rid, "expire_at": expire_1h})
        e2 = post("responses", e2b, key)
        v = view("responses", e2); show("responses", "E2", v, "previous_response_id=E1.id 续接")
    else:
        print("responses E1 失败，跳过 E2")
    time.sleep(a.gap)
    e3 = post("responses", body_cold("responses", a.model, px_r, a.max_out), key)
    v = view("responses", e3); show("responses", "E3", v, "同前缀重放（不带任何缓存字段）")
    time.sleep(a.gap)
    e4b = body_cold("responses", a.model, px_r, a.max_out, inj)
    e4b["expire_at"] = now + 700000
    e4 = post("responses", e4b, key)
    v = view("responses", e4); show("responses", "E4", v, "expire_at=now+700000 越界负向")

    print("-" * 138)
    print("判读：C2/M2/E3 的 cached>0 说明该协议隐式前缀缓存可用；")
    print("      C3/M3 的 HTTP 与回显说明显式缓存字段在非 Responses 协议上是被拒、被丢弃还是沉默接受；")
    print("      E2 的 400/200 决定 Responses 显式 Session 链是否成立；E4 是否 4xx 决定 expire_at 上限校验是否生效。")

    out = {"channel": a.channel, "model": a.model, "gateway": T.GATEWAY,
           "now": now, "expire_1h": expire_1h,
           "prefix_tokens_target": a.prefix_tokens, "rows": rows}
    os.makedirs(os.path.dirname(a.out) or ".", exist_ok=True)
    with open(a.out, "w", encoding="utf-8") as f:
        json.dump(out, f, ensure_ascii=False, indent=1)
    print("\n已落盘：%s" % a.out)


if __name__ == "__main__":
    main()
