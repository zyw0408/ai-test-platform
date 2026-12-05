# -*- coding: utf-8 -*-
"""渠道 455 / kimi-k3.1-pro，OpenAI chat 协议思维链截断扫描。

固定算法题 + reasoning_effort=high，max_tokens 从小到大递增，观察：
  - reasoning_content 是否出现、是否被 max_tokens 硬切
  - finish_reason 是否 length（预算被思考吃光）
  - 正文是否为空（只有思维链没有答案）
  - usage.reasoning_tokens 是否等于 max_tokens（撞顶）
  - 流式是否少了 [DONE] / 思考 delta 是否突然中断

用法：
  python probe_455_chat_maxtokens.py --max-tokens 128 --mode both
  python probe_455_chat_maxtokens.py --sweep 16,32,64
证据落盘：_tasks/455_chat_maxtoken_evidence/
"""
import argparse
import json
import os
import sys
import time
import urllib.error
import urllib.request

sys.path.insert(0, r"D:\AI接入测试平台\scripts")
import site_creds as S

BASE = "https://pinducloud.com.cn"
CHANNEL = "455"
MODEL = "kimi-k3.1-pro"
EVID = r"D:\AI接入测试平台\_tasks\455_chat_maxtoken_evidence"

# 需要多步推导的算法题（答案唯一：存在，3+4+2=9；dp 过程可核）
QUESTION = ("给定数组 nums=[3,34,4,12,5,2] 与目标 target=9，用 0/1 背包子集和"
            "判断是否存在子集和等于 9，请在推理里写出 dp 状态转移的关键步骤后再给结论。")


def key():
    return S.resolve("cn", "token") + "-" + CHANNEL


def body(max_tokens, stream):
    return {"model": MODEL,
            "messages": [{"role": "user", "content": QUESTION}],
            "max_tokens": max_tokens,
            "reasoning_effort": "high",
            "stream": stream}


def post(b, timeout=300):
    req = urllib.request.Request(
        BASE + "/v1/chat/completions", data=json.dumps(b, ensure_ascii=False).encode(),
        headers={"Authorization": "Bearer " + key(), "Content-Type": "application/json"},
        method="POST")
    t0 = time.time()
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.getcode(), round((time.time() - t0) * 1000, 1), r.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        return e.code, round((time.time() - t0) * 1000, 1), e.read().decode("utf-8", "replace")
    except Exception as e:
        return 0, round((time.time() - t0) * 1000, 1), "%s: %s" % (type(e).__name__, e)


def analyze_ns(mt, code, raw):
    r = {"max_tokens": mt, "stream": False, "http": code}
    if code != 200:
        r["error"] = raw[:300]
        return r
    d = json.loads(raw)
    ch = (d.get("choices") or [{}])[0]
    m = ch.get("message") or {}
    u = d.get("usage") or {}
    rc, ct = m.get("reasoning_content") or "", m.get("content") or ""
    rt = (u.get("completion_tokens_details") or {}).get("reasoning_tokens")
    r.update(finish=ch.get("finish_reason"),
             thinking_present=bool(rc), thinking_chars=len(rc),
             text_chars=len(ct),
             thinking_tail=rc[-40:], text_head=ct[:40],
             usage=u, reasoning_tokens=rt,
             completion=u.get("completion_tokens"),
             reasoning_hit_cap=(mt is not None and rt is not None and rt >= mt),
             total_hit_cap=(u.get("completion_tokens") == mt),
             answer_missing=(len(ct.strip()) == 0))
    return r


def analyze_s(mt, code, raw):
    r = {"max_tokens": mt, "stream": True, "http": code}
    if code != 200:
        r["error"] = raw[:300]
        return r
    think, text, tchunks, xchunks, usage, fin = [], [], 0, 0, None, None
    for blk in raw.replace("\r\n", "\n").split("\n\n"):
        for line in blk.split("\n"):
            if not line.startswith("data:"):
                continue
            payload = line[5:].strip()
            if payload == "[DONE]":
                continue
            try:
                o = json.loads(payload)
            except Exception:
                continue
            c0 = (o.get("choices") or [{}])[0]
            d = c0.get("delta") or {}
            if d.get("reasoning_content"):
                think.append(d["reasoning_content"]); tchunks += 1
            if d.get("content"):
                text.append(d["content"]); xchunks += 1
            if c0.get("finish_reason"):
                fin = c0["finish_reason"]
            if o.get("usage"):
                usage = o["usage"]
    rc, ct = "".join(think), "".join(text)
    rt = ((usage or {}).get("completion_tokens_details") or {}).get("reasoning_tokens")
    r.update(finish=fin, done_sent=raw.rstrip().endswith("[DONE]"),
             thinking_present=bool(rc), thinking_chars=len(rc), thinking_chunks=tchunks,
             text_chars=len(ct), text_chunks=xchunks,
             thinking_tail=rc[-40:], text_head=ct[:40],
             usage=usage, reasoning_tokens=rt, completion=(usage or {}).get("completion_tokens"),
             reasoning_hit_cap=(mt is not None and rt is not None and rt >= mt),
             total_hit_cap=((usage or {}).get("completion_tokens") == mt),
             answer_missing=(len(ct.strip()) == 0))
    return r


def run_one(mt, stream):
    b = body(mt, stream)
    code, ms, raw = post(b)
    tag = "chat_algo_%s_mt%d" % ("s" if stream else "ns", mt)
    os.makedirs(EVID, exist_ok=True)
    with open(os.path.join(EVID, tag + ".txt"), "w", encoding="utf-8") as f:
        f.write("CASE %s\nSTATUS %s\nMS %s\nREQUEST %s\n\n%s"
                % (tag, code, ms, json.dumps(b, ensure_ascii=False), raw))
    r = (analyze_s if stream else analyze_ns)(mt, code, raw)
    r.update(case=tag, ms=ms, raw_bytes=len(raw))
    return r


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--max-tokens", type=int)
    ap.add_argument("--mode", choices=["both", "ns", "s"], default="both")
    ap.add_argument("--sweep", help="逗号分隔的 max_tokens 列表")
    a = ap.parse_args()
    mts = [int(x) for x in a.sweep.split(",")] if a.sweep else ([a.max_tokens] if a.max_tokens else [1024])
    modes = {"both": [False, True], "ns": [False], "s": [True]}[a.mode]
    out = []
    for mt in mts:
        for st in modes:
            r = run_one(mt, st)
            out.append(r)
            print("%-24s http=%-3s %7sms finish=%-9s think=%-5s(text %s ch) text=%-5s rt=%-5s cap=%s%s"
                  % (r["case"], r.get("http"), r.get("ms"), r.get("finish"),
                     r.get("thinking_chars", "-"), r.get("thinking_chunks", "-"),
                     r.get("text_chars", "-"), r.get("reasoning_tokens", "-"),
                     r.get("reasoning_hit_cap", "-"),
                     "  ANSWER_MISSING" if r.get("answer_missing") else ""))
    path = os.path.join(EVID, "results.json")
    prev = {}
    if os.path.exists(path):
        try:
            prev = {x["case"]: x for x in json.load(open(path, encoding="utf-8"))}
        except Exception:
            prev = {}
    for r in out:
        prev[r["case"]] = r
    os.makedirs(EVID, exist_ok=True)
    json.dump(list(prev.values()), open(path, "w", encoding="utf-8"), ensure_ascii=False, indent=1)
    print("\nresults ->", path)


if __name__ == "__main__":
    main()
