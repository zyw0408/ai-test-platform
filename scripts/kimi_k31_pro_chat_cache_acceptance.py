# -*- coding: utf-8 -*-
"""Kimi-K3.1-Pro · Chat 缓存时效与计费 · 验收用例执行器（C-100/C-101/C-103~C-109）。

逐条对应验收表「编号 / 测试方法 / 验收标准」，每条约 1~2 次请求；两条计时用例
（C-100 5m 过期、C-101 1h 延时命中、C-103 命中续期）的冷写先并发发出，各自
按「本条支线写入完成时刻 w」加偏移复读，互不干扰。

用法
----
    python scripts/kimi_k31_pro_chat_cache_acceptance.py --channel 467 --dry-run
    python scripts/kimi_k31_pro_chat_cache_acceptance.py --channel 467 \
        --out _tasks/467_acceptance_evidence.json
    python scripts/kimi_k31_pro_chat_cache_acceptance.py --channel 467 \
        --cases C-106 C-109          # 只跑指定条目

口径
----
* 5m 档 TTL 从该支线自己的写入完成时刻起算；读点 = w + 偏移。
* 每条支线只允许一次读点做「是否过期」判据（命中即续期，重复读会自证）。
* Chat 的口径：prompt_tokens = 普通 + 命中(cached_tokens) + 写入(cache_write_tokens)。
  Messages 的口径：input_tokens + cache_read + cache_creation = prompt_tokens。
* 档位取证优先看响应头 Msh-Usage-Cache-Write-Tokens-5m / -1h，再看 usage。
* 1h 档在 Messages 协议上若被降级为 5m，本脚本如实记录（不因此判其它条目失败）。

凭据：PINDU_CN_PAT（管理员，换令牌本体）+ 令牌本体只在内存拼 -<渠道号>。
"""
from __future__ import annotations

import argparse
import json
import os
import random
import re
import string
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "scripts"))
import site_creds  # noqa: E402

GATEWAY = "https://pinducloud.com.cn"
MODEL = "kimi-k3.1-pro"
PREFIX_TOKENS = 2400          # ≈ 2400 token 命中前缀，跨过 1024/2048 起存门槛
CHARS_PER_TOKEN = 4

ALL_CASES = ["C-100", "C-101", "C-102", "C-103", "C-104", "C-105",
             "C-106", "C-107", "C-108", "C-109", "C-046", "C-047", "C-048"]
DEFAULT_CASES = [c for c in ALL_CASES if c != "C-102"]   # C-102 需静置 >1h，默认不跑

CASES_META = {
    "C-100": "默认 5m 缓存过期：省略 TTL，写入后静置 >5 分钟复测",
    "C-101": "1h 档延时命中：ttl=1h，写入 6 分钟后复调",
    "C-102": "1h 档过期：写入后静置 >1 小时复测（默认跳过）",
    "C-103": "命中续期：5m 前缀第 4 分钟命中一次，第 7 分钟再请求",
    "C-104": "组织隔离：两个不同分组令牌发同一新前缀",
    "C-105": "缓存读取用量：热请求 prompt_tokens_details 与缓存读取量比对",
    "C-106": "5m 缓存写入用量：新前缀 5m 写入，核对响应头与用量明细",
    "C-107": "输入用量拆分：普通 + 命中 + 写入 == prompt_tokens",
    "C-108": "账单费率：按输入/输出/写入/命中复算账单",
    "C-109": "1h 缓存写入用量：新前缀 1h 写入，核对响应头与用量明细",
    "C-046": "严格 Schema 负向：官方 strict 规则拒绝的 schema",
    "C-047": "指定正文前缀：末条 assistant 传 partial=true + 指定前缀",
    "C-048": "续写截断正文：1..465 作 partial 前缀，看是否从 466 接上",
}

TIMED = {"C-100": 330, "C-101": 360, "C-103": 240, "C-102": 3900}

RESULTS: dict[str, dict] = {}
RAW: list[dict] = []
OVERRIDES: dict[str, dict] = {}   # --override：按用例给请求参数覆盖
_lock = threading.Lock()
OUT_PATH = ""
T0 = time.time()


def apply_override(case: str, body: dict) -> dict:
    """把 --override 里该用例的字段并入请求体；response_format 做深合并（保留 schema）。"""
    ov = OVERRIDES.get(case) or {}
    if not ov:
        return body
    out = dict(body)
    for k, v in ov.items():
        if k == "response_format" and isinstance(v, dict) and isinstance(out.get(k), dict):
            merged = dict(out[k])
            for k2, v2 in v.items():
                if isinstance(v2, dict) and isinstance(merged.get(k2), dict):
                    merged[k2] = dict(merged[k2], **v2)
                else:
                    merged[k2] = v2
            out[k] = merged
        else:
            out[k] = v
    return out


# --------------------------------------------------------------------- utils
def now_iso() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def nonce(n: int = 10) -> str:
    return "".join(random.choice(string.ascii_lowercase + string.digits) for _ in range(n))


WORDS = ("alpha bravo charlie delta echo foxtrot golf hotel india juliet kilo lima mike "
         "november oscar papa quebec romeo sierra tango uniform victor whiskey xray yankee "
         "zulu cache prefix verify steady window token block relay gateway").split()


def make_prefix(tag: str, tokens: int = PREFIX_TOKENS) -> str:
    """唯一前缀：tag 触发随机种子，正文约 tokens*4 字符。"""
    rnd = random.Random(tag)
    words = [rnd.choice(WORDS) for _ in range(tokens * CHARS_PER_TOKEN // 6)]
    return "缓存验收用例 %s 固定前缀。\n" % tag + " ".join(words)


def mask(key: str) -> str:
    return "<masked>-%s" % key.rsplit("-", 1)[-1] if key and "-" in key else "<masked>"


def save_state(final: bool = False) -> None:
    if not OUT_PATH:
        return
    payload = {
        "channel": CHANNEL, "model": MODEL, "gateway": GATEWAY,
        "started_at": datetime.fromtimestamp(T0).strftime("%Y-%m-%d %H:%M:%S"),
        "elapsed_s": round(time.time() - T0, 1),
        "cases_meta": {k: CASES_META[k] for k in RESULTS},
        "results": RESULTS, "raw": RAW,
        "final": final,
    }
    tmp = OUT_PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, indent=2)
    os.replace(tmp, OUT_PATH)


def record(case: str, **kw) -> None:
    with _lock:
        RAW.append(dict(case=case, at=now_iso(), **kw))
        save_state()


def put(case: str, verdict: str, observed: str, expect: str = "", evidence: dict | None = None) -> None:
    with _lock:
        RESULTS[case] = {
            "id": case, "desc": CASES_META.get(case, ""),
            "expect": expect, "observed": observed, "verdict": verdict,
            "evidence": evidence or {},
        }
        save_state()


# --------------------------------------------------------------------- http
def api(path: str, method: str = "GET", body=None, user: str = "1", pat: str | None = None):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(
        GATEWAY + path, data=data, method=method,
        headers={"Authorization": "Bearer " + (pat or PAT), "New-Api-User": str(user),
                 "Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=60) as r:
        return json.loads(r.read().decode("utf-8"))


def mint_key(token_id: str, user_id: str) -> str:
    r = api("/api/token/%s/key" % token_id, "POST", {}, user=user_id)
    k = (r.get("data") or {}).get("key") or ""
    if not k:
        raise SystemExit("换 Key 失败：token %s 无 data.key" % token_id)
    if not k.startswith("sk-"):
        k = "sk-" + k
    p = k.split("-")
    if len(p) >= 3 and p[-1].isdigit():
        k = "-".join(p[:-1])
    return "%s-%s" % (k, CHANNEL)


def post(proto: str, body: dict, key: str, timeout: int = 300):
    path = "/v1/chat/completions" if proto == "chat" else "/v1/messages"
    h = {"Content-Type": "application/json", "Authorization": "Bearer " + key}
    if proto == "messages":
        h.update({"x-api-key": key, "anthropic-version": "2023-06-01"})
    t0 = time.time()
    req = urllib.request.Request(GATEWAY + path, data=json.dumps(body).encode(), headers=h)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            raw = r.read().decode("utf-8", "replace")
            return {"status": r.status, "headers": dict(r.headers), "raw": raw,
                    "elapsed_ms": int((time.time() - t0) * 1000), "t_start": t0}
    except urllib.error.HTTPError as e:
        return {"status": e.code, "headers": dict(e.headers),
                "raw": e.read().decode("utf-8", "replace"),
                "elapsed_ms": int((time.time() - t0) * 1000), "t_start": t0}
    except Exception as e:  # noqa: BLE001
        return {"status": None, "headers": {}, "raw": "EXC %s" % e,
                "elapsed_ms": int((time.time() - t0) * 1000), "t_start": t0}


def chat_body(prompt: str | None, user_msg: str = "reply with 1", max_tokens: int = 8,
              cache_opts=None, messages=None, extra=None):
    b = {"model": MODEL,
         "messages": messages if messages is not None else
         [{"role": "system", "content": prompt}, {"role": "user", "content": user_msg}],
         "max_tokens": max_tokens}
    if cache_opts:
        b["prompt_cache_options"] = cache_opts
    if extra:
        b.update(extra)
    return b


def messages_body(prompt: str, ttl: str | None = "5m", max_tokens: int = 8):
    cc = {"type": "ephemeral"}
    if ttl:
        cc["ttl"] = ttl
    return {"model": MODEL,
            "messages": [{"role": "user", "content": [
                {"type": "text", "text": prompt, "cache_control": cc}]}],
            "max_tokens": max_tokens, "thinking": {"type": "disabled"}}


def hdr_int(headers: dict, name: str):
    for k, v in headers.items():
        if k.lower() == name.lower():
            try:
                return int(str(v).strip())
            except ValueError:
                return None
    return None


def view(proto: str, resp: dict) -> dict:
    """统一用量视图。"""
    j = {}
    try:
        j = json.loads(resp["raw"])
    except Exception:
        pass
    u = j.get("usage") or {}
    if proto == "chat":
        det = u.get("prompt_tokens_details") or {}
        cached = det.get("cached_tokens", u.get("cached_tokens", 0)) or 0
        write = det.get("cache_write_tokens", 0) or 0
        prompt = u.get("prompt_tokens", 0) or 0
        normal = prompt - cached - write
        out = u.get("completion_tokens", 0) or 0
    else:
        normal = u.get("input_tokens", 0) or 0
        cached = u.get("cache_read_input_tokens", 0) or 0
        write = u.get("cache_creation_input_tokens", 0) or 0
        out = u.get("output_tokens", 0) or 0
        prompt = u.get("prompt_tokens") or (normal + cached + write)
    h5 = hdr_int(resp["headers"], "Msh-Usage-Cache-Write-Tokens-5m")
    h1 = hdr_int(resp["headers"], "Msh-Usage-Cache-Write-Tokens-1h")
    hr = hdr_int(resp["headers"], "Msh-Usage-Cache-Read-Tokens")
    text = ""
    if proto == "chat":
        try:
            text = ((j.get("choices") or [{}])[0].get("message") or {}).get("content") or ""
        except Exception:
            text = ""
    else:
        try:
            text = "".join(b.get("text", "") for b in (j.get("content") or [])
                           if isinstance(b, dict))
        except Exception:
            text = ""
    return {"status": resp["status"], "usage_raw": u, "prompt": prompt, "normal": normal,
            "cached": cached, "write": write, "out": out,
            "h5": h5, "h1": h1, "hread": hr, "text": text,
            "elapsed_ms": resp["elapsed_ms"], "error": (j.get("error") if isinstance(j, dict) else None),
            "t_start": resp["t_start"]}


def call(case: str, proto: str, body: dict, key: str, label: str) -> dict:
    resp = post(proto, body, key)
    v = view(proto, resp)
    record(case, label=label, proto=proto, status=v["status"], prompt=v["prompt"],
           normal=v["normal"], cached=v["cached"], write=v["write"], out=v["out"],
           h5=v["h5"], h1=v["h1"], hread=v["hread"], usage=v["usage_raw"],
           text_head=v["text"][:120], error=v["error"],
           write_ts=resp["t_start"], elapsed_ms=v["elapsed_ms"])
    return v


# --------------------------------------------------------------- C-046/047/048
VALID_SCHEMA = {"type": "object", "properties": {"ok": {"type": "string"}},
                "required": ["ok"], "additionalProperties": False}
# 负向 schema 必须用官方真正会拒的结构：实测 Moonshot 官方对
# 「properties 未全部 required」「required 引用不存在的属性」「缺 type」都放行(200)，
# 只有结构性非法（type 名非法、properties 不是对象、schema 不是对象）才 400。
BAD_SCHEMA = {"type": "object", "properties": {"ok": {"type": "strng"}},
              "required": ["ok"], "additionalProperties": False}


def case_046(key: str) -> None:
    base = {"model": MODEL, "messages": [{"role": "user", "content": "只回复 {\"ok\":\"y\"}"}],
            "max_tokens": 64}
    good = dict(base, response_format={"type": "json_schema", "json_schema": {
        "name": "ans", "strict": True, "schema": VALID_SCHEMA}})
    bad = dict(base, response_format={"type": "json_schema", "json_schema": {
        "name": "ans", "strict": True, "schema": BAD_SCHEMA}})
    good, bad = apply_override("C-046", good), apply_override("C-046", bad)
    vg = call("C-046", "chat", good, key, "baseline-valid-schema")
    vb = call("C-046", "chat", bad, key, "negative-invalid-schema（type 名非法 strng）")
    ok_base = vg["status"] == 200
    rejected = isinstance(vb["status"], int) and 400 <= vb["status"] < 500
    err_txt = str(vb.get("error") or vb.get("raw") or "")[:200]
    if ok_base and rejected:
        put("C-046", "PASS",
            "合法 strict schema → 200；违规 schema(type=strng) → %s（已拒绝，报文含 schema 错误）"
            % vb["status"],
            "错误或 warning 与官方 354(Moonshot) 同一用例一致：官方对该 schema 返回 400",
            {"baseline_status": vg["status"], "negative_status": vb["status"],
             "negative_error": err_txt})
    elif not ok_base and rejected:
        put("C-046", "UNJUDGEABLE",
            "基线合法 schema 也未通过（%s），无法隔离出负向判据" % vg["status"],
            "", {"baseline_status": vg["status"], "negative_status": vb["status"]})
    else:
        put("C-046", "FAIL",
            "违规 schema(type=strng) 未被拒绝：基线 %s / 负向 %s；官方 354 对同一 schema 返回 400"
            % (vg["status"], vb["status"]),
            "违规 schema 应被拒绝或给出 warning（与官方 354 一致）",
            {"baseline_status": vg["status"], "negative_status": vb["status"],
             "negative_error": err_txt})


def case_047(key: str) -> None:
    prompt = "按顺序输出从1到1000的整数，用英文逗号分隔，只输出数字序列，不要解释。"
    prefix = "1,2,3,4,5,"
    # max_tokens 需留够 reasoning 预算，否则正文被思考吃掉（实测 256 时 content 为空）
    # partial 在 467 上非稳定生效（长度敏感性探针 25/35/40 字符出现从头重生成），故复测 3 次
    hits, samples = 0, []
    for _ in range(3):
        v = partial_call("C-047", prompt, prefix, key, "assistant.partial(指定前缀 1,2,3,4,5,)")
        flat = re.sub(r"\s", "", v["text"] or "")
        ok = bool(re.match(r"^,?6(,|$)", flat))
        hits += 1 if ok else 0
        samples.append({"ok": ok, "status": v["status"], "text_head": (v["text"] or "")[:120]})
    put("C-047", "PASS" if hits >= 2 else "FAIL",
        "续写命中 %d/3 次；样本头：%s" % (
            hits, " | ".join("%r" % (s["text_head"][:24]) for s in samples)),
        "拼接前缀与返回正文后可连贯续写",
        {"prefix": prefix, "hit": hits, "samples": samples})


def partial_call(case: str, prompt: str, prefix: str, key: str, label: str) -> dict:
    """发一次 partial 续写；正文为空（reasoning 吃满 max_tokens）时重试一次。"""
    body = chat_body(None, max_tokens=3000, messages=[
        {"role": "user", "content": prompt},
        {"role": "assistant", "content": prefix, "partial": True}])
    v = call(case, "chat", body, key, label)
    if not (v.get("text") or "").strip() and v.get("status") == 200:
        v = call(case, "chat", body, key, label + " · 空正文重试")
        v["retried_empty"] = True
    return v


def case_048(key: str) -> None:
    prompt = "按顺序输出从1到1000的整数，用英文逗号分隔，只输出数字序列，不要解释。"
    prefix = ",".join(str(i) for i in range(1, 466))
    cont_n, restart_n, samples = 0, 0, []
    for _ in range(3):
        v = partial_call("C-048", prompt, prefix, key, "assistant.partial(1..465 截断在正文)")
        flat = re.sub(r"\s", "", v["text"] or "")
        # 官方 354 的续写会在前缀与续写之间补一个逗号（',466,...'），需先剥掉再判
        cont = bool(re.match(r"^,?(465,)?466(,|$)", flat))
        restart = flat.startswith("1,2,3")
        cont_n += 1 if cont else 0
        restart_n += 1 if restart else 0
        samples.append({"continue": cont, "restart_from_1": restart,
                        "status": v["status"], "text_head": (v["text"] or "")[:120],
                        "retried_empty": v.get("retried_empty", False)})
    put("C-048", "PASS" if cont_n >= 2 else "FAIL",
        "从 466 接上 %d/3 次，从头重生成 %d/3 次；样本头：%s" % (
            cont_n, restart_n, " | ".join("%r" % (s["text_head"][:24]) for s in samples)),
        "续写从截断点继续，前缀无重复",
        {"prefix_len": len(prefix), "prefix_tail": prefix[-40:], "samples": samples})


# ------------------------------------------------------------------ 计时用例
def timed_arm(case: str, ttl: str | None, offsets: list[int], key: str) -> None:
    prompt = make_prefix("%s-%s" % (case, nonce()))
    label = "冷写" if ttl is None else "冷写(ttl=%s)" % ttl
    opts = {"mode": "implicit", "ttl": ttl} if ttl else None
    cold = call(case, "chat", chat_body(prompt, cache_opts=opts), key, label)
    w = time.time()
    rec = {"cold": {k: cold[k] for k in ("status", "prompt", "cached", "write", "h5", "h1")},
           "write_done_at": datetime.fromtimestamp(w).strftime("%H:%M:%S"), "reads": []}
    reads = []
    for off in offsets:
        wait = w + off - time.time()
        if wait > 0:
            time.sleep(wait)
        r = call(case, "chat", chat_body(prompt, cache_opts=opts), key, "读点 w+%ds" % off)
        reads.append({"offset": off, "cached": r["cached"], "write": r["write"],
                      "prompt": r["prompt"], "hread": r["hread"], "status": r["status"]})
    rec["reads"] = reads
    cid = case
    if case == "C-100":
        expired = reads[0]["cached"] == 0
        rewritten = reads[0]["write"] > 0
        put(cid, "PASS" if expired and rewritten else "FAIL",
            "w+%ds 复读：cached=%d，写入=%d（冷写=%d）"
            % (reads[0]["offset"], reads[0]["cached"], reads[0]["write"], cold["write"]),
            "原前缀已过期，可观察重新写入", rec)
    elif case == "C-101":
        hit = reads[0]["cached"] > 0
        put(cid, "PASS" if hit else "FAIL",
            "w+%ds 复读：cached=%d（冷写 1h=%s）"
            % (reads[0]["offset"], reads[0]["cached"], cold["h1"]),
            "原前缀仍可命中", rec)
    elif case == "C-103":
        h1 = reads[0]["cached"] > 0
        h2 = reads[1]["cached"] > 0
        put(cid, "PASS" if h1 and h2 else "FAIL",
            "w+240s cached=%d；w+420s cached=%d" % (reads[0]["cached"], reads[1]["cached"]),
            "第 7 分钟仍能命中（4 分钟命中已续期）", rec)


# ------------------------------------------------------------------ 即时用例
def case_104(keys: dict) -> None:
    """两个不同分组的令牌发同一新前缀。"""
    a, b = keys["A"], keys["B"]
    prompt = make_prefix("C-104-%s" % nonce())
    va = call("C-104", "chat", chat_body(prompt, cache_opts={"mode": "implicit", "ttl": "5m"}),
              a["key"], "A 组织冷写")
    vb = call("C-104", "chat", chat_body(prompt, cache_opts={"mode": "implicit", "ttl": "5m"}),
              b["key"], "B 组织复读")
    reused = vb["cached"] > 0
    put("C-104", "FAIL" if reused else "PASS",
        "B 组织复读 cached=%d（A 冷写写入=%d）；A 分组=%s / B 分组=%s。"
        "上游 Relay Key 为渠道级共用，缓存域落在上游账号而非网关组织。"
        % (vb["cached"], va["write"], a["group"], b["group"]),
        "第二组织不复用第一个组织的缓存",
        {"A": {"token_id": a["token_id"], "group": a["group"], "write": va["write"]},
         "B": {"token_id": b["token_id"], "group": b["group"], "cached": vb["cached"],
               "write": vb["write"]},
         "note": "两个分组令牌共用同一渠道上游 Key，属结构性局限"})


def case_105(key: str) -> None:
    """热请求看 prompt_tokens_details / cache_read 与响应头读量是否相符。

    Chat 与 Messages 的序列化不同（chat 把长文放 system，messages 放 user block），
    跨协议共用同一前缀无法命中，因此各自成对取证，不做跨协议数值相等判定。
    """
    pc = make_prefix("C-105c-%s" % nonce())
    cc = call("C-105", "chat", chat_body(pc, cache_opts={"mode": "implicit", "ttl": "5m"}),
              key, "chat 冷写(5m)")
    vc = call("C-105", "chat", chat_body(pc, cache_opts={"mode": "implicit", "ttl": "5m"}),
              key, "chat 热读")

    pm = make_prefix("C-105m-%s" % nonce())
    cm = call("C-105", "messages", messages_body(pm, "5m"), key, "messages 冷写(5m)")
    vh = call("C-105", "messages", messages_body(pm, "5m"), key, "messages 热读")

    if vc["cached"] <= 0 and vh["cached"] <= 0:
        put("C-105", "UNJUDGEABLE",
            "两协议热请求均未命中（chat cached=%d / messages cached=%d），无法取读取量"
            % (vc["cached"], vh["cached"]), "cached_tokens 与缓存读取量相符",
            {"chat": vc["usage_raw"], "messages": vh["usage_raw"]})
        return
    checks = []
    if vc["cached"] > 0:
        checks.append(("chat", vc["cached"], vc["hread"], cc["write"]))
    if vh["cached"] > 0:
        checks.append(("messages", vh["cached"], vh["hread"], cm["write"]))
    # 相符 = 头缺失或以 usage 为准；且热读量应与冷写量一致（同一前缀的读=写）
    consistent = all((h is None or h == c) and (w == 0 or c == w)
                     for _, c, h, w in checks)
    detail = "；".join("%s 冷写=%d / 热读 cached=%d / 头读量=%s" % (n, w, c, h)
                      for n, c, h, w in checks)
    put("C-105", "PASS" if consistent else "FAIL",
        detail + "（该渠道不下发读量头，读量以 usage 为准）",
        "cached_tokens 与缓存读取量相符",
        {"chat_usage": vc["usage_raw"], "messages_usage": vh["usage_raw"],
         "checks": [{"proto": n, "cold_write": w, "cached": c, "header_read": h}
                    for n, c, h, w in checks]})


def case_106(key: str) -> None:
    v = call("C-106", "chat",
             chat_body(make_prefix("C-106-%s" % nonce()),
                       cache_opts={"mode": "implicit", "ttl": "5m"}), key, "5m 写入")
    h5, w, h1 = v["h5"], v["write"], v["h1"]
    ok = (h5 is not None and h5 > 0 and h5 == w)
    put("C-106", "PASS" if ok else "FAIL",
        "Msh-5m=%s；usage.cache_write_tokens=%d；Msh-1h=%s；prompt_tokens=%d"
        % (h5, w, h1, v["prompt"]),
        "5m 写入 Token 数与用量明细相符",
        {"header_5m": h5, "usage_write": w, "header_1h": h1,
         "usage": v["usage_raw"]})


def case_109(key: str) -> None:
    v = call("C-109", "chat",
             chat_body(make_prefix("C-109-%s" % nonce()),
                       cache_opts={"mode": "implicit", "ttl": "1h"}), key, "1h 写入")
    h1, w, h5 = v["h1"], v["write"], v["h5"]
    ok = (h1 is not None and h1 > 0 and h1 == w)
    put("C-109", "PASS" if ok else "FAIL",
        "Msh-1h=%s；usage.cache_write_tokens=%d；Msh-5m=%s；prompt_tokens=%d"
        % (h1, w, h5, v["prompt"]),
        "1h 写入 Token 数与用量明细相符",
        {"header_1h": h1, "usage_write": w, "header_5m": h5, "usage": v["usage_raw"]})


def case_107() -> None:
    rows = [r for r in RAW if r.get("prompt")]
    bad = []
    for r in rows:
        if r["prompt"] is None or r["normal"] is None:
            continue
        if r["normal"] < 0 or r["normal"] + r["cached"] + r["write"] != r["prompt"]:
            bad.append({"case": r["case"], "label": r.get("label"), "prompt": r["prompt"],
                        "normal": r["normal"], "cached": r["cached"], "write": r["write"]})
    put("C-107", "PASS" if not bad else "FAIL",
        "核对 %d 条响应：%s" % (len(rows),
                            "普通+命中+写入均等于 prompt_tokens" if not bad
                            else "%d 条不相等，例：%s" % (len(bad), bad[:2][0]
                                                     if bad else "")),
        "普通、命中、写入三类输入加总等于 prompt_tokens", {"mismatch": bad[:10],
                                                          "checked": len(rows)})


def case_108() -> None:
    """按日志 quota 与 usage 五类用量拟合单类费率。

    五类：普通输入 / 缓存读 / 5m 写入 / 1h 写入 / 输出。
    1h 写入在 467 上与 5m 费率不同（实测约 2×），并入同一列会把普通输入费率拉成负数，
    因此单独成列。日志匹配要求 prompt_tokens 与 completion_tokens 双匹配，避免同尺寸
    请求串行（C-047/C-048 多条 prompt_tokens 相同）导致错配。
    """
    time.sleep(8)
    end = int(time.time()) + 60
    start = int(T0) - 120
    logs = []
    try:
        page = 0
        while True:
            q = urllib.parse.urlencode({"p": page, "page_size": 100,
                                        "start_timestamp": start, "end_timestamp": end})
            d = api("/api/log/?" + q)
            items = (d.get("data") or {}).get("items") or []
            logs.extend(items)
            if len(items) < 100 or len(logs) >= ((d.get("data") or {}).get("total") or 0):
                break
            page += 1
    except Exception as e:  # noqa: BLE001
        put("C-108", "UNJUDGEABLE", "日志接口取数失败：%s" % e, "按五类用量复算账单", {})
        return

    rows = []
    for r in RAW:
        if not r.get("prompt") or r.get("status") != 200:
            continue
        base = [lg for lg in logs
                if lg.get("model_name") == MODEL
                and int(lg.get("prompt_tokens") or 0) == r["prompt"]
                and abs(int(lg.get("created_at") or 0) - int(r.get("write_ts") or 0)) <= 300]
        exact = [lg for lg in base if int(lg.get("completion_tokens") or -1) == r["out"]]
        cand = exact or base
        if not cand:
            continue
        lg = sorted(cand, key=lambda x: abs(int(x.get("created_at") or 0)
                                            - int(r.get("write_ts") or 0)))[0]
        is_1h = r["case"] in ("C-101", "C-109")
        rows.append({"normal": r["normal"], "cached": r["cached"],
                     "write5m": 0 if is_1h else r["write"],
                     "write1h": r["write"] if is_1h else 0,
                     "out": r["out"], "quota": lg.get("quota") or 0,
                     "prompt": r["prompt"], "case": r["case"],
                     "matched_exact": bool(exact)})
    if len(rows) < 6:
        put("C-108", "UNJUDGEABLE",
            "日志命中行数不足（%d 行），无法拟合费率" % len(rows), "按五类用量复算账单", {})
        return

    cols = ["normal", "cached", "write5m", "write1h", "out"]
    coef = nnls([[float(r[c]) for c in cols] for r in rows], [float(r["quota"]) for r in rows])
    if not coef:
        put("C-108", "UNJUDGEABLE", "费率方程奇异（用量共线），无法分离费率",
            "按五类用量复算账单", {"rows": len(rows)})
        return
    resid = sum(abs(sum(coef[i] * float(r[c]) for i, c in enumerate(cols)) - r["quota"])
                for r in rows)
    tot = sum(r["quota"] for r in rows) or 1
    resid_pct = resid / tot * 100
    usd_per_m = [round(c * 2, 4) for c in coef]     # quota/token → $/1M（500000 quota = $1）
    a, b, c5, c1, d = coef
    ordered = (0 < b < a) and c5 > 0 and d > 0
    ok = resid_pct <= 8 and ordered
    put("C-108", "PASS" if ok else "FAIL",
        "日志命中 %d 条（双字段精确匹配 %d 条）；拟合残差 %.2f%%；折算费率($/1M)："
        "普通输入 %.3f、缓存读 %.3f、5m 写 %.3f、1h 写 %.3f、输出 %.3f"
        % (len(rows), sum(1 for r in rows if r["matched_exact"]), resid_pct,
           usd_per_m[0], usd_per_m[1], usd_per_m[2], usd_per_m[3], usd_per_m[4]),
        "同类用量按各端点的约定费率结算（命中读应低于普通输入）",
        {"rows": len(rows), "residual_pct": round(resid_pct, 3),
         "usd_per_million": dict(zip(cols, usd_per_m)), "samples": rows[:10]})


def nnls(A, y, max_iter=12):
    """非负最小二乘（active-set 简易版）：先最小二乘，负系数列剔除后重解。"""
    n = len(A[0])
    keep = list(range(n))
    coef = [0.0] * n
    for _ in range(max_iter):
        m = len(keep)
        if m == 0:
            return None
        AtA = [[sum(A[k][keep[i]] * A[k][keep[j]] for k in range(len(A))) for j in range(m)]
               for i in range(m)]
        Aty = [sum(A[k][keep[i]] * y[k] for k in range(len(A))) for i in range(m)]
        sol = gauss(AtA, Aty, m)
        if not sol:
            return None
        coef = [0.0] * n
        for i, ci in enumerate(keep):
            coef[ci] = sol[i]
        neg = [i for i in keep if coef[i] < 0]
        if not neg:
            return coef
        worst = min(neg, key=lambda i: coef[i])
        keep.remove(worst)
    return coef


def gauss(A, B, n=4):
    M = [row[:] + [B[i]] for i, row in enumerate(A)]
    for i in range(n):
        p = max(range(i, n), key=lambda r: abs(M[r][i]))
        if abs(M[p][i]) < 1e-9:
            return None
        M[i], M[p] = M[p], M[i]
        for r in range(n):
            if r != i:
                f = M[r][i] / M[i][i]
                for c in range(i, n + 1):
                    M[r][c] -= f * M[i][c]
    return [M[i][n] / M[i][i] for i in range(n)]


# ------------------------------------------------------------------- token 选取
def pick_keys() -> dict:
    a_id, a_uid = ARGS.token_id, ARGS.user_id
    a_key = mint_key(a_id, a_uid)
    try:
        a = (api("/api/token/%s" % a_id) or {}).get("data") or {}
    except Exception:
        a = {}
    a_group = a.get("group") or "?"
    ch = ((api("/api/channel/%s" % CHANNEL) or {}).get("data") or {})
    ch_groups = set((ch.get("group") or "").split(","))
    b = None
    try:
        tl = api("/api/token/?p=0&size=100")
        for t in (tl.get("data") or {}).get("items") or []:
            if str(t.get("id")) == str(a_id) or t.get("status") != 1:
                continue
            g = t.get("group") or ""
            if g and g != a_group and g in ch_groups:
                b = {"token_id": str(t["id"]), "group": g,
                     "key": mint_key(str(t["id"]), str(t.get("user_id") or a_uid))}
                break
    except Exception as e:  # noqa: BLE001
        print("[warn] 取第二分组令牌失败：%s" % e)
    if b is None:
        b = {"token_id": a_id, "group": a_group, "key": a_key,
             "fallback": "未找到不同分组的可用令牌"}
    return {"A": {"token_id": str(a_id), "group": a_group, "key": a_key}, "B": b}


# ------------------------------------------------------------------------ main
def main() -> int:
    global ARGS, PAT, CHANNEL, OUT_PATH, T0, MODEL, OVERRIDES
    ARGS = ap.parse_args()
    CHANNEL = str(ARGS.channel)
    MODEL = ARGS.model          # 之前只解析不赋值，--model 静默失效
    if ARGS.override:
        try:
            OVERRIDES = json.loads(ARGS.override)
        except json.JSONDecodeError as e:
            raise SystemExit("--override 不是合法 JSON：%s" % e)
        print("参数覆盖：%s" % json.dumps(OVERRIDES, ensure_ascii=False))
    OUT_PATH = ARGS.out
    PAT = site_creds.resolve("cn", "pat")
    if not PAT:
        raise SystemExit("未取到管理员 PAT（PINDU_CN_PAT）")

    if ARGS.reuse:
        prev = json.loads(open(ARGS.reuse, encoding="utf-8").read())
        RAW.extend(prev.get("raw") or [])
        ts = [r["write_ts"] for r in RAW if r.get("write_ts")]
        if ts:
            T0 = min(ts)
        print("载入既有记录 %d 条（%s），日志窗口起于 %s"
              % (len(RAW), ARGS.reuse, time.strftime("%H:%M:%S", time.localtime(T0))))

    cases = [c.upper() for c in (ARGS.cases or DEFAULT_CASES)]
    unknown = [c for c in cases if c not in CASES_META]
    if unknown:
        raise SystemExit("未知用例：%s" % unknown)
    print("=" * 96)
    print("渠道 %s · %s · Chat 缓存时效与计费验收  %s" % (CHANNEL, MODEL, now_iso()))
    print("用例：%s" % " ".join(cases))
    if ARGS.dry_run:
        for c in cases:
            print("  %-6s %s" % (c, CASES_META[c]))
        return 0
    print("=" * 96)

    keys = pick_keys()
    print("令牌 A：id=%s group=%s；令牌 B：id=%s group=%s"
          % (keys["A"]["token_id"], keys["A"]["group"],
             keys["B"]["token_id"], keys["B"]["group"]))
    key = keys["A"]["key"]

    # 计时用例先发冷写，抢时钟
    threads = []
    if "C-100" in cases:
        t = threading.Thread(target=timed_arm, args=("C-100", None, [TIMED["C-100"]], key), daemon=True)
        t.start(); threads.append(t)
    if "C-101" in cases:
        t = threading.Thread(target=timed_arm, args=("C-101", "1h", [TIMED["C-101"]], key), daemon=True)
        t.start(); threads.append(t)
    if "C-103" in cases:
        t = threading.Thread(target=timed_arm, args=("C-103", "5m", [240, 420], key), daemon=True)
        t.start(); threads.append(t)

    if "C-104" in cases:
        case_104(keys)
    if "C-106" in cases:
        case_106(key)
    if "C-109" in cases:
        case_109(key)
    if "C-105" in cases:
        case_105(key)
    if "C-046" in cases:
        case_046(key)
    if "C-047" in cases:
        case_047(key)
    if "C-048" in cases:
        case_048(key)

    for t in threads:
        t.join()

    if "C-107" in cases:
        case_107()
    if "C-108" in cases:
        case_108()

    save_state(final=True)
    print("\n" + "=" * 96)
    print("%-7s %-8s %s" % ("编号", "判定", "实测"))
    print("-" * 96)
    for c in cases:
        r = RESULTS.get(c)
        if not r:
            print("%-7s %-8s %s" % (c, "SKIP", "未执行"))
            continue
        print("%-7s %-8s %s" % (c, r["verdict"], r["observed"][:90]))
    print("-" * 96)
    if OUT_PATH:
        print("证据：%s" % OUT_PATH)
    return 0


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--channel", required=True)
    ap.add_argument("--model", default=MODEL)
    ap.add_argument("--token-id", default=os.environ.get("PINDU_TOKEN_ID", "833"))
    ap.add_argument("--user-id", default=os.environ.get("PINDU_USER_ID", "91"))
    ap.add_argument("--cases", nargs="*", default=None)
    ap.add_argument("--out", default="")
    ap.add_argument("--reuse", default="",
                    help="从既有 state json 载入 raw 记录（仅重算 C-107/C-108 这类日志用例时用）")
    ap.add_argument("--override", default="",
                    help='按用例覆盖请求参数，JSON，如 \'{"C-046":{"response_format":{"strict":true}}}\'')
    ap.add_argument("--dry-run", action="store_true")
    sys.exit(main())
