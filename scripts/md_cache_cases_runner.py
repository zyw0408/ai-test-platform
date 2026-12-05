# -*- coding: utf-8 -*-
"""按 md 原文（缓存检测测试用例-KIMI-K3.1-Pro.md）复刻三个 TC 共 38 轮。

用法：
    python scripts/md_cache_cases_runner.py --channel 473 [--out xxx.json] [--skip-wait]

与 _tasks/_md_cases_runner.py 的差异（仅两处）：
  1. 取 Key 走管理员 PAT → POST /api/token/<id>/key → pinned_key(key, channel)。
     原因：473 的 sk- relay Key 已失效，/v1/* 一律 401 Invalid token。
  2. 每轮额外抓 cache_write 的别名字段（claude_cache_creation_5_m_tokens /
     claude_cache_creation_1_h_tokens / 顶层 cache_write_tokens）与 Msh-* 响应头，
     用于在 md 主字段缺失时说明「是字段缺失还是确实没写」。

口径：每轮按 md 的断言逐条判 PASS / FAIL / UNJUDGEABLE（字段缺失无法取证）。
"""
import sys, os, json, random, string, time, argparse

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "scripts"))
sys.stdout.reconfigure(encoding="utf-8")
import site_creds  # noqa: E402
import requests  # noqa: E402

GATEWAY = "https://www.pinducloud.com.cn"
MODEL = "kimi-k3.1-pro"
WAIT = 450  # md 用例1 R9 规定等 450s

ap = argparse.ArgumentParser()
ap.add_argument("--channel", required=True)
ap.add_argument("--model", default=MODEL)
ap.add_argument("--token-id", default=os.environ.get("PINDU_TOKEN_ID", "833"))
ap.add_argument("--user-id", default=os.environ.get("PINDU_USER_ID", "91"))
ap.add_argument("--out", default=None)
ap.add_argument("--skip-wait", action="store_true", help="跳过 450s 等待（仅冒烟）")
args = ap.parse_args()

MODEL = args.model


def mint_key(pin_channel, token_id, user_id):
    """用管理员 PAT 换取令牌本体，再挂 -<渠道号> 后缀锁定渠道。Key 只在内存。"""
    pat = site_creds.resolve("cn", "pat")
    if not pat:
        raise SystemExit("未取到管理员 PAT（PINDU_CN_PAT）")
    r = requests.post("%s/api/token/%s/key" % (GATEWAY, token_id),
                      json={}, headers={"Authorization": "Bearer " + pat,
                                        "Content-Type": "application/json",
                                        "New-Api-User": str(user_id)}, timeout=60)
    if r.status_code != 200:
        raise SystemExit("换 Key 失败 HTTP %s：%s" % (r.status_code, r.text[:200]))
    key = (r.json().get("data") or {}).get("key") or ""
    if not key:
        raise SystemExit("换 Key 返回里没有 data.key")
    if not key.startswith("sk-"):
        key = "sk-" + key
    parts = key.split("-")
    if len(parts) >= 3 and parts[-1].isdigit():
        key = "-".join(parts[:-1])
    return "%s-%s" % (key, pin_channel)


KEY = mint_key(args.channel, args.token_id, args.user_id)
H = {"Authorization": "Bearer " + KEY, "Content-Type": "application/json"}
RESULTS = []


def nonce(n=12):
    return "".join(random.choice(string.ascii_lowercase + string.digits) for _ in range(n))


def prefix(tag, reps=50):
    line = "前缀行 unique-%s 0123456789 abcdefghijklmnopqrstuvwxyz\n" % tag
    return "".join(line for _ in range(reps))


TOOLS1 = [{"type": "function", "function": {"name": "f1", "description": "tool one",
                                            "parameters": {"type": "object", "properties": {}}}}]
TOOLS2 = TOOLS1 + [{"type": "function", "function": {"name": "f2", "description": "tool two",
                                                     "parameters": {"type": "object", "properties": {}}}}]


def post(body, stream=False):
    b = dict(body)
    b["model"] = MODEL
    b.setdefault("max_tokens", 16)
    return requests.post(GATEWAY + "/v1/chat/completions", json=b, headers=H,
                         timeout=240, stream=stream)


def write_aliases(usage, headers):
    """md 主字段之外，所有可能承载「写入量」的位置，作为取证补充。"""
    u = usage or {}
    d = u.get("prompt_tokens_details") or {}
    return {
        "ptd.cache_write_tokens": d.get("cache_write_tokens", "<absent>"),
        "top.cache_write_tokens": u.get("cache_write_tokens", "<absent>"),
        "claude_5m": u.get("claude_cache_creation_5_m_tokens", "<absent>"),
        "claude_1h": u.get("claude_cache_creation_1_h_tokens", "<absent>"),
        "cache_creation_input_tokens": u.get("cache_creation_input_tokens", "<absent>"),
        "hdrs": {k: v for k, v in (headers or {}).items()
                 if "msh" in k.lower() or "cache" in k.lower()},
    }


def rec(cid, name, r, extra=None, stream=False):
    """抓取一轮的全部取证面。同一 response 只消费一次（流式不可重放）。"""
    if r is not None and getattr(r, "_mdrow", None) is not None:
        row = r._mdrow
        if cid != "tmp":
            row["case"], row["round"] = cid, name
        if extra:
            row.update(extra)
        return row
    row = {"case": cid, "round": name, "status": r.status_code if r is not None else None,
           "headers": dict(r.headers) if r is not None else {},
           "usage": None, "done": None, "chunks": None, "raw_err": None}
    if r is None:
        return row
    if stream:
        last, n, done = None, 0, False
        for raw_line in r.iter_lines(decode_unicode=False):
            if not raw_line:
                continue
            line = raw_line.decode("utf-8", "replace").strip()
            if not line.startswith("data:"):
                continue
            d = line[5:].strip()
            if d == "[DONE]":
                done = True
                continue
            try:
                o = json.loads(d)
            except ValueError:
                continue
            n += 1
            if isinstance(o.get("usage"), dict):
                last = o["usage"]
        row.update({"usage": last, "done": done, "chunks": n})
    else:
        try:
            j = r.json()
            row["usage"] = j.get("usage")
        except ValueError:
            row["raw_err"] = r.text[:400]
    row["write_aliases"] = write_aliases(row.get("usage"), row["headers"])
    if extra:
        row.update(extra)
    if r is not None:
        r._mdrow = row
    RESULTS.append(row)
    d = (row.get("usage") or {}).get("prompt_tokens_details") or {}
    wa = row["write_aliases"]
    print("  %-22s st=%-4s prompt=%-6s cached=%-10s write=%-10s 5m=%-6s 1h=%-6s%s" % (
        name, row["status"], (row.get("usage") or {}).get("prompt_tokens"),
        d.get("cached_tokens", "<absent>"), d.get("cache_write_tokens", "<absent>"),
        wa["claude_5m"], wa["claude_1h"],
        "" if not stream else " chunks=%s done=%s" % (row["chunks"], row["done"])), flush=True)
    return row


def g(row, key):
    d = (row.get("usage") or {}).get("prompt_tokens_details") or {}
    if key == "cached":
        return d.get("cached_tokens", None), ("cached_tokens" in d)
    if key == "write":
        return d.get("cache_write_tokens", None), ("cache_write_tokens" in d)
    return None, False


def check(cond_list):
    """cond_list: [(label, ok_bool_or_None)]  None = 无法取证。"""
    fails, unk = [], []
    for label, ok in cond_list:
        if ok is False:
            fails.append(label)
        elif ok is None:
            unk.append(label)
    if fails:
        return "FAIL", fails + [("UNK:" + u) for u in unk]
    if unk:
        return "UNJUDGEABLE", unk
    return "PASS", []


def verdict(cid, name, r, cond_list, extra=None, stream=False):
    row = rec(cid, name, r, extra, stream)
    v, why = check(cond_list)
    row["verdict"], row["why"] = v, why
    print("      -> %s %s" % (v, why if why else ""), flush=True)
    return row


def body(text, pco=None, **kw):
    b = {"messages": [{"role": "user", "content": text}]}
    if pco is not None:
        b["prompt_cache_options"] = pco
    b.update(kw)
    return b


# ---------- 前缀标定 ----------
print("### 前缀标定", flush=True)
cal = rec("cal", "前缀标定 reps=50", post(body(prefix(nonce()) + "\n只答 ok")))
CAL_PT = (cal.get("usage") or {}).get("prompt_tokens")
print("   reps=50 -> prompt_tokens=%s" % CAL_PT, flush=True)

# ================= 用例1 主干链路 =================
print("\n### 用例1 TC-261109165618-BB0D 缓存写入主干链路", flush=True)
C1 = "TC1"

tag12 = nonce()
P12 = prefix(tag12)
B2 = body(P12 + "\n只答 ok", {"mode": "implicit", "ttl": "5m"})

r = post(body(prefix(nonce()) + "\n只答 ok"))
w, wex = g(rec("tmp", "R1 probe", r), "write")
c, _ = g(RESULTS[-1], "cached")
verdict(C1, "R1 t_a1 省略pco", r, [
    ("status!=200", r.status_code == 200),
    ("write>800", wex and w > 800),
    ("cached==0", None if c is None else c == 0)])

r = post(B2)
w, wex = g(rec("tmp2", "R2 probe", r), "write")
c, _ = g(RESULTS[-1], "cached")
pt = (RESULTS[-1].get("usage") or {}).get("prompt_tokens")
verdict(C1, "R2 t_a2 implicit+5m 首写", r, [
    ("status!=200", r.status_code == 200),
    ("prompt<=600", None if pt is None else pt > 600),
    ("write>800", wex and w > 800),
    ("cached==0", None if c is None else c == 0)])

for rid, nm, pco in [("R3 t_c1", "ttl=''", {"mode": "implicit", "ttl": ""}),
                     ("R4 t_c2", "ttl=30m", {"mode": "implicit", "ttl": "30m"}),
                     ("R5 t_c3", "mode=null", {"mode": None}),
                     ("R6 t_c4", "ttl=null", {"mode": "implicit", "ttl": None})]:
    r = post(body(prefix(nonce()) + "\n只答 ok", pco))
    rec("tmp3", nm, r)
    w, wex = g(RESULTS[-1], "write")
    verdict(C1, "%s %s" % (rid, nm), r, [
        ("status!=200", r.status_code == 200),
        ("write>800", wex and w > 800)])

r = post(body("短前缀 " + nonce() + " 只答 ok"))
rec("tmp4", "R7 probe", r)
w, wex = g(RESULTS[-1], "write")
verdict(C1, "R7 t_b1 前缀不足256块", r, [
    ("status!=200", r.status_code == 200),
    ("write字段缺失", wex and w == 0)])

r = post(body(prefix(nonce(), reps=10) + " 只答 ok"))
rec("tmp5", "R8 probe", r)
w, wex = g(RESULTS[-1], "write")
verdict(C1, "R8 t_b2 刚跨256门槛", r, [
    ("status!=200", r.status_code == 200),
    ("write<=200", wex and w > 200)])

if args.skip_wait:
    print("  [skip-wait] 跳过 R9 的 450s 等待", flush=True)
    r9, r10 = None, None
else:
    print("  ... 等 %ds 以验证 5m 过期 ..." % WAIT, flush=True)
    time.sleep(WAIT)
    r9 = post(B2)
    rec("tmp6", "R9 probe", r9)
    w9, wex9 = g(RESULTS[-1], "write")
    c9, _ = g(RESULTS[-1], "cached")
    verdict(C1, "R9 t1 等450s后原样重放R2", r9, [
        ("cached!=0（5m 未过期？）", None if c9 is None else c9 == 0),
        ("write>800", wex9 and w9 > 800)])
    r10 = post(B2)
    rec("tmp7", "R10 probe", r10)
    w10, wex10 = g(RESULTS[-1], "write")
    c10, _ = g(RESULTS[-1], "cached")
    verdict(C1, "R10 t2 立即重放R9", r10, [
        ("cached<=800", None if c10 is None else c10 > 800),
        ("write!=0", wex10 and w10 == 0)])

# ================= 用例2 档位语义 =================
print("\n### 用例2 TC-261109165549-ADE0 缓存写入档位语义", flush=True)
C2 = "TC2"

tag1h = nonce()
P1h = prefix(tag1h)
B_1h = body(P1h + "\n只答 ok", {"mode": "implicit", "ttl": "1h"})

r = post(B_1h)
rec("tmp8", "R1 probe", r)
w, wex = g(RESULTS[-1], "write")
verdict(C2, "R1 t_a3 implicit+1h 首写", r, [
    ("status!=200", r.status_code == 200),
    ("write>800", wex and w > 800)])

r = post(B_1h)
rec("tmp9", "R2 probe", r)
w, wex = g(RESULTS[-1], "write")
c, _ = g(RESULTS[-1], "cached")
verdict(C2, "R2 t1 同前缀命中1h", r, [
    ("status!=200", r.status_code == 200),
    ("write!=0", wex and w == 0),
    ("cached<=800", None if c is None else c > 800)])

r = post(body(prefix(nonce()) + "\n只答 ok", {"ttl": "1h"}))
rec("tmp10", "R3 probe", r)
w, wex = g(RESULTS[-1], "write")
verdict(C2, "R3 t_a4 只传ttl=1h省略mode", r, [
    ("status!=200", r.status_code == 200),
    ("write>800", wex and w > 800)])

tagd2 = nonce()
Pd2 = prefix(tagd2)
r = post(body(Pd2 + "\n只答 ok", {"mode": "implicit", "ttl": "5m"}))
rec("tmp11", "R4 probe", r)
w, wex = g(RESULTS[-1], "write")
verdict(C2, "R4 t_d2 5m基线", r, [
    ("status!=200", r.status_code == 200),
    ("write>800", wex and w > 800)])

r = post(body(Pd2 + "\n只答 ok", {"mode": "implicit", "ttl": "1h"}))
rec("tmp12", "R5 probe", r)
w, wex = g(RESULTS[-1], "write")
c, _ = g(RESULTS[-1], "cached")
verdict(C2, "R5 t_d2_switch 改ttl=1h", r, [
    ("cached<=800", None if c is None else c > 800),
    ("write!=0", wex and w == 0)])

r = post(body(P1h + "\n只答 ok", {"mode": "implicit", "ttl": "5m"}))
rec("tmp13", "R6 probe", r)
w, wex = g(RESULTS[-1], "write")
c, _ = g(RESULTS[-1], "cached")
verdict(C2, "R6 t_d3_switch 1h前缀改5m", r, [
    ("cached<=800", None if c is None else c > 800),
    ("write!=0", wex and w == 0)])

tagd4 = nonce()
Pd4 = prefix(tagd4)
B_d4 = body(Pd4 + "\n只答 ok", {"mode": "implicit", "ttl": "1h"})
r = post(B_d4)
rec("tmp14", "R7 probe", r)
w, wex = g(RESULTS[-1], "write")
verdict(C2, "R7 t_d4 implicit+1h 写", r, [
    ("status!=200", r.status_code == 200),
    ("write>800", wex and w > 800)])

r = post(body(Pd4 + "\n只答 ok", {"mode": "explicit"}))
rec("tmp15", "R8 probe", r)
w, wex = g(RESULTS[-1], "write")
c, _ = g(RESULTS[-1], "cached")
verdict(C2, "R8 t_d4_read mode=explicit", r, [
    ("status!=200（explicit 不可用）", r.status_code == 200),
    ("cached<=800", None if c is None else c > 800),
    ("write!=0", wex and w == 0)])

tagS = nonce()
PS = prefix(tagS)
B_ss = body(PS + "\n只答 ok", {"mode": "implicit", "ttl": "1h"},
            stream=True, stream_options={"include_usage": True})
r = post(B_ss, stream=True)
rec("tmp16", "R9 probe", r, stream=True)
w, wex = g(RESULTS[-1], "write")
verdict(C2, "R9 t_s1 SSE 1h首写", r, [
    ("status!=200", r.status_code == 200),
    ("未收[DONE]", RESULTS[-1]["done"] is True),
    ("write>800", wex and w > 800)], stream=True)

r = post(B_ss, stream=True)
rec("tmp17", "R10 probe", r, stream=True)
w, wex = g(RESULTS[-1], "write")
c, _ = g(RESULTS[-1], "cached")
verdict(C2, "R10 t_s2 SSE 原样重放", r, [
    ("status!=200", r.status_code == 200),
    ("未收[DONE]", RESULTS[-1]["done"] is True),
    ("cached<=800", None if c is None else c > 800),
    ("write!=0", wex and w == 0)], stream=True)

r = post(body(prefix(nonce()) + "\n只答 ok", {"mode": "implicit", "ttl": "1h"},
              stream=True, stream_options={"include_usage": False}), stream=True)
hd = {k: v for k, v in r.headers.items() if any(t in k.lower() for t in ("msh", "cache-", "usage"))}
rec("tmp18", "R11 probe", r, {"tier_headers": hd}, stream=True)
verdict(C2, "R11 t_s3 SSE include_usage=false", r, [
    ("status!=200", r.status_code == 200),
    ("未收[DONE]", RESULTS[-1]["done"] is True)], stream=True)

# ================= 用例3 参数边界与缓存键 =================
print("\n### 用例3 TC-261109165508-B6E8 参数边界与缓存键构成矩阵", flush=True)
C3 = "TC3"

for rid, nm, pco in [("R1 ttl='1H'大写", "ttl=1H", {"mode": "implicit", "ttl": "1H"}),
                     ("R2 mode=123整数", "mode=123", {"mode": 123}),
                     ("R3 ttl=300整数", "ttl=300", {"mode": "implicit", "ttl": 300})]:
    r = post(body(prefix(nonce()) + "\n只答 ok", pco))
    rec("tmp19", nm, r)
    verdict(C3, rid, r, [("status!=400（应拒绝）", r.status_code == 400)])

r = post(body(prefix(nonce()) +
              "\n请在回答中包含 prompt_cache_breakpoint 这个词，只答 ok"))
rec("tmp20", "R4 probe", r)
verdict(C3, "R4 t_d7 断点字样", r, [
    ("5xx", r.status_code < 500),
    ("无usage", bool(RESULTS[-1].get("usage")))])

tagK = nonce()
PK = prefix(tagK)
r = post(body(PK + "\n只答 ok", {"mode": "implicit", "ttl": "5m"},
              reasoning_effort="low", tools=TOOLS1))
rec("tmp21", "R5 probe", r)
w, wex = g(RESULTS[-1], "write")
verdict(C3, "R5 t_k0 家族X基线", r, [
    ("status!=200", r.status_code == 200),
    ("write>800", wex and w > 800)])

r = post(body(PK + "\n只答 ok", {"mode": "implicit", "ttl": "5m"},
              reasoning_effort="high", tools=TOOLS1))
rec("tmp22", "R6 probe", r)
w, wex = g(RESULTS[-1], "write")
c, _ = g(RESULTS[-1], "cached")
verdict(C3, "R6 t_k1 effort low->high", r, [
    ("cached!=0", None if c is None else c == 0),
    ("write>800", wex and w > 800)])

r = post(body(PK + "\n只答 ok", {"mode": "implicit", "ttl": "5m"},
              reasoning_effort="low", tools=TOOLS2))
rec("tmp23", "R7 probe", r)
w, wex = g(RESULTS[-1], "write")
c, _ = g(RESULTS[-1], "cached")
verdict(C3, "R7 t_k2 tools 1->2", r, [
    ("cached!=0（应重写）", None if c is None else c == 0),
    ("write>800", wex and w > 800)])

mid = PK[: len(PK) // 2] + "X" + PK[len(PK) // 2 + 1:]
r = post(body(mid + "\n只答 ok", {"mode": "implicit", "ttl": "5m"},
              reasoning_effort="low", tools=TOOLS1))
rec("tmp24", "R8 probe", r)
c, _ = g(RESULTS[-1], "cached")
verdict(C3, "R8 t_k3 扰动在前缀中部", r, [
    ("cached!=0", None if c is None else c == 0)])

r = post(body(PK + "\n尾部追加扰动 0123456789\n只答 ok", {"mode": "implicit", "ttl": "5m"},
              reasoning_effort="low", tools=TOOLS1))
rec("tmp25", "R9 probe", r)
c, _ = g(RESULTS[-1], "cached")
verdict(C3, "R9 t_k4 扰动在前缀尾部", r, [
    ("cached<=800", None if c is None else c > 800)])

tagD8 = nonce()
PD8 = prefix(tagD8)
APPEND5 = prefix(nonce(), reps=8)   # ≈190 token，使追加后 prompt 落入 [1280,1536)
APPEND1 = "再补一句约三十个 token 的尾部内容用于测试追加形态"  # ≈25 token
r = post(body(PD8 + "\n只答 ok", {"mode": "implicit", "ttl": "5m"}))
rec("tmp26", "R10 probe", r)
w, wex = g(RESULTS[-1], "write")
verdict(C3, "R10 t_d8a 追加形态基线", r, [
    ("status!=200", r.status_code == 200),
    ("write>800", wex and w > 800)])

r = post(body(PD8 + APPEND5 + "\n只答 ok", {"mode": "implicit", "ttl": "5m"}))
rec("tmp27", "R11 probe", r)
w, wex = g(RESULTS[-1], "write")
c, _ = g(RESULTS[-1], "cached")
pt = (RESULTS[-1].get("usage") or {}).get("prompt_tokens")
verdict(C3, "R11 t_d8b 追加文本", r, [
    ("status!=200", r.status_code == 200),
    ("prompt不在[1280,1536)", None if pt is None else 1280 <= pt < 1536),
    ("cached<=800", None if c is None else c > 800),
    ("write<=0", wex and w > 0)])

r = post(body(PD8 + APPEND5 + APPEND1 + "\n只答 ok", {"mode": "implicit", "ttl": "5m"}))
rec("tmp28", "R12 probe", r)
w, wex = g(RESULTS[-1], "write")
c, _ = g(RESULTS[-1], "cached")
verdict(C3, "R12 t_d8c 再追加约30token", r, [
    ("write!=0", wex and w == 0),
    ("cached<=800", None if c is None else c > 800)])

for rid, with_reason in [("R13/R14 t_d10a/b 多轮A组不回传", False),
                          ("R15/R16 t_d10c/d 多轮B组回传", True)]:
    tag = nonce()
    msgs = [{"role": "system", "content": prefix(tag)},
            {"role": "user", "content": "回答一个问题"},
            {"role": "assistant", "content": "这是一个回答"}]
    if with_reason:
        msgs[2]["reasoning_content"] = "这是思考过程，用于测试回传形态"
    msgs.append({"role": "user", "content": "再答一句"})
    bb = {"messages": msgs, "prompt_cache_options": {"mode": "implicit", "ttl": "5m"}}
    r = post(bb)
    rec("tmp29", rid + " 基线", r)
    w, wex = g(RESULTS[-1], "write")
    verdict(C3, rid + " 基线", r, [("write>800", wex and w > 800)])
    r = post(bb)
    rec("tmp30", rid + " 重放", r)
    c, _ = g(RESULTS[-1], "cached")
    verdict(C3, rid + " 重放", r, [("cached<=800", None if c is None else c > 800)])

r = post(body(prefix(nonce()) + "\n只答 ok", {"mode": "readonly", "ttl": "5m"}))
rec("tmp31", "R17 probe", r)
verdict(C3, "R17 t_d11 mode=readonly", r, [("status!=400（应拒绝）", r.status_code == 400)])

# ---------- 汇总 ----------
print("\n" + "=" * 78, flush=True)
SUMMARY = {}
for row in RESULTS:
    if row.get("verdict"):
        SUMMARY[row["case"]] = SUMMARY.get(row["case"], [0, 0, 0])
        idx = {"PASS": 0, "FAIL": 1, "UNJUDGEABLE": 2}[row["verdict"]]
        SUMMARY[row["case"]][idx] += 1
tot = [0, 0, 0]
for k in ("TC1", "TC2", "TC3"):
    if k in SUMMARY:
        v = SUMMARY[k]
        print("%s  PASS=%d FAIL=%d UNJUDGEABLE=%d" % (k, v[0], v[1], v[2]), flush=True)
        for i in range(3):
            tot[i] += v[i]
print("TOTAL PASS=%d FAIL=%d UNJUDGEABLE=%d / %d" % (tot[0], tot[1], tot[2],
      sum(tot)), flush=True)

if args.out:
    with open(args.out, "w", encoding="utf-8") as f:
        json.dump({"channel": args.channel, "gateway": GATEWAY, "model": MODEL,
                   "calibration_prompt_tokens": CAL_PT, "summary": SUMMARY,
                   "total": {"pass": tot[0], "fail": tot[1], "unjudgeable": tot[2]},
                   "rounds": RESULTS}, f, ensure_ascii=False, indent=1)
    print("written: %s" % args.out, flush=True)
