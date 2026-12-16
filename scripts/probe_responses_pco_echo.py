# -*- coding: utf-8 -*-
"""Responses 协议 prompt_cache_options 回显探针（一次性最小探针）

客户反馈：kimi-k3-pro 的 /v1/responses 响应里没有回显 prompt_cache_options 字段。

本探针只做一件事：向指定渠道各发 1 个非流式 /v1/responses 请求，请求体顶层带
prompt_cache_options={"mode":"implicit","ttl":"5m"}，然后检查响应 JSON 顶层
是否回显该字段（存在性 + 值 + 同批复显的其他请求字段，用于判断是谁在裁剪）。

用法:
  python scripts/probe_responses_pco_echo.py --channels 502 354
  python scripts/probe_responses_pco_echo.py --channels 502 354 --model kimi-k3.1-pro
"""
import argparse
import json
import os
import sys
import time
import urllib.error
import urllib.request

GATEWAY = "https://pinducloud.com.cn"
DEFAULT_MODEL = "kimi-k3.1-pro"
PCO = {"mode": "implicit", "ttl": "5m"}
PROMPT = "请只回答 OK。"
TIMEOUT = 120

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
HDR_HINTS = ("msh-", "cache", "request-id", "x-request", "trace",
             "x-new-api", "x-upstream", "server", "content-type")


# ---------------------------------------------------------------- 凭据
def get_relay_key():
    sys.path.insert(0, os.path.join(ROOT, "scripts"))
    try:
        import site_creds
        k = site_creds.resolve("cn", "token")
        if k:
            return k
    except Exception:
        pass
    for name in ("NEWAPI_ADMIN_KEY", "PINDU_CN_TOKEN", "NEWAPI_KEY"):
        if os.environ.get(name):
            return os.environ[name]
    import winreg
    with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Environment") as reg:
        for name in ("NEWAPI_ADMIN_KEY", "PINDU_CN_TOKEN"):
            try:
                v, _ = winreg.QueryValueEx(reg, name)
                if v:
                    return v
            except FileNotFoundError:
                pass
    raise RuntimeError("未找到 relay Key（NEWAPI_ADMIN_KEY / PINDU_CN_TOKEN）")


def pinned_key(raw, channel):
    base = raw.strip()
    parts = base.split("-")
    if len(parts) >= 3 and parts[-1].isdigit():
        base = "-".join(parts[:-1])
    return "%s-%s" % (base, channel)


def mask(key):
    return key[:6] + "***" + key[-4:] if len(key) > 12 else "***"


# ---------------------------------------------------------------- 请求
def call(channel, model, key):
    body = {"model": model, "input": PROMPT, "max_output_tokens": 32,
            "prompt_cache_options": dict(PCO)}
    data = json.dumps(body, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        GATEWAY + "/v1/responses", data=data, method="POST",
        headers={"Content-Type": "application/json",
                 "Authorization": "Bearer " + key,
                 "Accept": "application/json"})
    t0 = time.time()
    rec = {"channel": channel, "model": model, "request_body": body,
           "url": GATEWAY + "/v1/responses"}
    try:
        with urllib.request.urlopen(req, timeout=TIMEOUT) as r:
            raw = r.read().decode("utf-8", "replace")
            rec["status"] = r.status
            rec["headers"] = {k: v for k, v in r.getheaders()
                              if any(h in k.lower() for h in HDR_HINTS)}
    except urllib.error.HTTPError as e:
        raw = e.read().decode("utf-8", "replace")
        rec["status"] = e.code
        rec["headers"] = {k: v for k, v in (e.headers or {}).items()
                          if any(h in k.lower() for h in HDR_HINTS)}
    except Exception as e:  # 网络层
        rec["status"] = None
        rec["error"] = "%s: %s" % (type(e).__name__, e)
        raw = ""
    rec["elapsed_s"] = round(time.time() - t0, 2)
    rec["raw"] = raw

    d = None
    try:
        d = json.loads(raw)
    except Exception:
        pass
    if isinstance(d, dict):
        rec["resp_keys"] = sorted(d.keys())
        rec["echo_presence"] = ("prompt_cache_options" in d)
        rec["echo_value"] = d.get("prompt_cache_options", "<缺键>")
        rec["usage"] = d.get("usage")
        rec["resp_id"] = d.get("id")
        rec["resp_model"] = d.get("model")
        # 同批「请求字段是否被回显」对照：判断裁剪层是只丢 pco，还是整体重建报文
        rec["other_echo"] = {k: d.get(k, "<缺键>") for k in
                            ("max_output_tokens", "store", "instructions",
                             "parallel_tool_calls", "tool_choice", "tools")}
    else:
        rec["resp_keys"] = []
        rec["echo_presence"] = None
        rec["echo_value"] = "<非 JSON / 解析失败>"
    return rec


# ---------------------------------------------------------------- 输出
def show(rec):
    print("=" * 74)
    print("渠道 %s | 模型 %s | HTTP %s | %ss | 凭据 %s"
          % (rec["channel"], rec["model"], rec["status"],
             rec["elapsed_s"], rec.get("key_masked", "")))
    print("  请求体 prompt_cache_options = %r" % (PCO,))
    if rec.get("error"):
        print("  网络错误: %s" % rec["error"])
    if rec["echo_presence"] is None:
        print("  ✗ 回包不是 JSON，无法判定回显；原始前 300 字:")
        print("    %s" % (rec.get("raw", "")[:300].replace("\n", " ")))
        return
    flag = "✓ 回显" if rec["echo_presence"] else "✗ 未回显（缺键）"
    print("  响应顶层 prompt_cache_options: %s → %r" % (flag, rec["echo_value"]))
    print("  响应顶层键(%d): %s" % (len(rec["resp_keys"]), ", ".join(rec["resp_keys"])))
    print("  其他请求字段回显: %s" % json.dumps(rec["other_echo"], ensure_ascii=False))
    print("  usage: %s" % json.dumps(rec["usage"], ensure_ascii=False))
    print("  resp_id=%r  resp_model=%r" % (rec["resp_id"], rec["resp_model"]))
    if rec.get("headers"):
        print("  关键响应头: %s" % json.dumps(rec["headers"], ensure_ascii=False))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--channels", nargs="+", default=["502", "354"])
    ap.add_argument("--model", default=DEFAULT_MODEL)
    ap.add_argument("--out", default="")
    args = ap.parse_args()

    raw_key = get_relay_key()
    out = {"gateway": GATEWAY, "model": args.model, "prompt": PROMPT,
           "request_prompt_cache_options": PCO,
           "captured_at_local": time.strftime("%Y-%m-%d %H:%M:%S"),
           "captured_at_epoch": int(time.time()), "channels": {}}

    for ch in args.channels:
        key = pinned_key(raw_key, ch)
        rec = call(ch, args.model, key)
        rec["key_masked"] = mask(key)
        rec.pop("key", None)
        out["channels"][ch] = rec
        show(rec)

    # 结论汇总
    print("=" * 74)
    print("【汇总】")
    for ch, rec in out["channels"].items():
        s = {True: "回显", False: "未回显", None: "无法判定"}[rec["echo_presence"]]
        print("  渠道 %-5s HTTP %-5s → prompt_cache_options %s"
              % (ch, rec["status"], s))

    if args.out:
        os.makedirs(os.path.dirname(args.out), exist_ok=True) if os.path.dirname(args.out) else None
        with open(args.out, "w", encoding="utf-8") as f:
            json.dump(out, f, ensure_ascii=False, indent=2)
        print("\n[OK] 原始报文已落盘: %s" % os.path.abspath(args.out))


if __name__ == "__main__":
    main()
