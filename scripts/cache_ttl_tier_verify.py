# -*- coding: utf-8 -*-
"""
kimi-k3.1-pro · 缓存档位（隐式 / 5m / 1h）实效验证

设计要点（相对上一版的关键修正）
--------------------------------
上一版把读点对齐在「总墙钟 t=270s / t=360s」，但冷写入阶段本身就要跑
数分钟，早写完的支线到读点时已远超 TTL，晚写完的支线又还没到期，
判定必然失真。

本版改为 **每条支线独立计时**：每条支线自己完成冷写入，记录该次写入的
完成时刻 w，然后在 w+270s 或 w+360s 复读。TTL 从该支线自己的写入完成
时刻起算，这才符合上游缓存的真实语义。

关键约束：**每个读点独占一条支线，每条支线只读一次**。5m 档存在「命中
即续期」，若同一条支线先读 270s 再读 360s，360s 命中的将是刚刚被续期的
缓存，测不出自然过期——上一版正是栽在这里。

矩阵
----
  渠道     8 个  ×  协议 3 种  ×  流式/非流式  ×  档位 3 种 × 读点 2 个
           = 288 条支线
  档位     I 隐式（不带 cache_control）
           M 显式 5m  cache_control: {"type":"ephemeral"}
           H 显式 1h  cache_control: {"type":"ephemeral","ttl":"1h"}
  读点     w+270s（4分30秒，5m 档寿命之内，应命中）
           w+360s（6分钟，5m 档寿命之外，应过期）

三档使用**正文互不相同、总字符数严格一致**的输入，避免按前缀互相借缓存。

判定口径
--------
只取**首次读取**（rep=0）作为过期判据。第二次读取发生在首次读取之后，
若首次已过期，它会当场触发重写，第二次读到的就是这次新写入的缓存，
只能证明「重写成功」，不能用来判断是否过期。

采集
----
裸 socket 抓完整原始响应头（可看到重复头/非常规头），单列：
  Msh-Usage-Cache-Write-Tokens-5m / -1h、X-New-Api-Version、
  usage 原始 JSON、档位字段（ephemeral_5m/1h_input_tokens）、命中率。

用法
----
    python scripts/cache_ttl_tier_verify.py
    python scripts/cache_ttl_tier_verify.py --channels 391,361 --repeat 1
    python scripts/cache_ttl_tier_verify.py --dry-run
"""
import os
import ssl
import json
import time
import socket
import winreg
import argparse
import threading
import concurrent.futures as cf
from datetime import datetime

GW_HOST = "pinducloud.com.cn"
GW_PORT = 443
MODEL = "kimi-k3.1-pro"
DEFAULT_CHANNELS = ["391", "361", "412", "418", "420", "417", "372", "376"]
PROTOS = ["messages", "responses", "chat"]
PROTO_LABEL = {
    "messages": ("Anthropic Messages", "/v1/messages"),
    "responses": ("OpenAI Responses", "/v1/responses"),
    "chat": ("OpenAI Chat", "/v1/chat/completions"),
}

# (tag, 档位名, cache_control 或 None)
TIER_DEFS = [
    ("I", "隐式缓存（不带 cache_control）", None),
    ("M", "显式 5m 档", {"type": "ephemeral"}),
    ("H", "显式 1h 档", {"type": "ephemeral", "ttl": "1h"}),
]
READ_POINTS = [270, 360]
TTL_5M = 300    # 5m 档的理论寿命（秒）。读点晚于它仍未命中属正常过期；
                # 早于它却未命中才是异常（expired-early）。
POOL = 64         # 工作线程数。写入与读取拆成两个阶段后，sleep 发生在调度线程上，
                  # 不再占用工作线程，因此不需要「每条臂一个线程」。
MASK_KEY = True   # 落盘前抹掉 arm["key"]，避免管理员 Key 明文进报告数据
OUT = "reports/cache_ttl_tier_verify.json"

_lock = threading.Lock()
_done = 0
_total = 0
_t_start = 0.0


# --------------------------------------------------------------------------- key
def get_admin_key():
    for n in ("NEWAPI_ADMIN_KEY", "NEWAPI_ADMIN_TOKEN"):
        v = os.environ.get(n)
        if v:
            return v
    with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Environment") as reg:
        for n in ("NEWAPI_ADMIN_KEY", "NEWAPI_ADMIN_TOKEN", "NEWAPI_KEY", "API_KEY"):
            try:
                return winreg.QueryValueEx(reg, n)[0]
            except OSError:
                continue
    raise RuntimeError("未找到管理员 Key")


def base_key(raw):
    if raw.startswith("sk-"):
        p = raw.split("-")
        if len(p) >= 3 and p[-1].isdigit():
            return "-".join(p[:-1])
    return raw


def mask_key(k):
    """落盘脱敏：整体抹掉，只保留渠道后缀用于核对。
    旧版把完整管理员 Key 写进 JSON，报告一旦外发即泄露凭据。"""
    if not k:
        return k
    tail = k.rsplit("-", 1)[-1] if "-" in k else ""
    return f"<masked>-{tail}" if tail else "<masked>"


# ------------------------------------------------------------------------ build
# 三档使用「正文完全不同」的输入，而不只是开头换 nonce：
# 同一条支线若与其它档位共享正文，上游按前缀命中时会把别档写入的缓存
# 借给本档，三档就测不出各自独立的写入与过期行为。
TIER_FILLER = {
    "I": "The quick brown fox jumps over the lazy dog. ",
    "M": "Pack my box with five dozen liquor jugs today. ",
    "H": "Sphinx of black quartz judge my vow right now. ",
}
PROMPT_CHARS = 11200


def build_prompt(nonce, tier):
    """约 2000 token 固定前缀，跨过 1024 token 起存门槛。
    三档正文取不同语句（互不相同），但总字符数严格一致，
    使三档的输入规模可比，而内容又完全独立、不会互相借缓存。"""
    sent = TIER_FILLER[tier]
    prefix = f"Cache TTL verification nonce {nonce}. Tier {tier}. Respond with 1. "
    body = (sent * ((PROMPT_CHARS // len(sent)) + 2))[:PROMPT_CHARS - len(prefix)]
    return prefix + body


def build_request(proto, stream, prompt, key, cache_control):
    if proto == "messages":
        path = "/v1/messages"
        body = {
            "model": MODEL,
            "messages": [{"role": "user", "content": [{"type": "text", "text": prompt}]}],
            "max_tokens": 1,
            "thinking": {"type": "disabled"},
            "stream": stream,
        }
        # 2026-12-25 渠道 166（Moonshot 原厂）实测：顶层 cache_control 与块级等效，
        # 统一放顶层，避免三协议三种位置
        if cache_control:
            body["cache_control"] = cache_control
        extra = f"x-api-key: {key}\r\nanthropic-version: 2023-06-01\r\n"
    elif proto == "responses":
        path = "/v1/responses"
        if cache_control:
            blk = {"type": "input_text", "text": prompt, "cache_control": cache_control}
            inp = [{"role": "user", "content": [blk]}]
        else:
            inp = prompt
        # 部分上游（如 421）要求 max_output_tokens > 16，取 32 仍是最小开销
        body = {"model": MODEL, "input": inp, "max_output_tokens": 32,
                "thinking": {"type": "disabled"}, "stream": stream}
        extra = f"Authorization: Bearer {key}\r\n"
    else:
        path = "/v1/chat/completions"
        if cache_control:
            content = [{"type": "text", "text": prompt, "cache_control": cache_control}]
        else:
            content = prompt
        body = {"model": MODEL, "messages": [{"role": "user", "content": content}],
                "max_tokens": 1, "stream": stream}
        extra = f"Authorization: Bearer {key}\r\n"
    data = json.dumps(body, ensure_ascii=False).encode("utf-8")
    head = (f"POST {path} HTTP/1.1\r\nHost: {GW_HOST}\r\n"
            f"Content-Type: application/json\r\nContent-Length: {len(data)}\r\n"
            f"Accept: */*\r\nConnection: close\r\n{extra}\r\n").encode("utf-8")
    return head + data


# ----------------------------------------------------------------------- decode
def dechunk(text):
    out, i, n = [], 0, len(text)
    while i < n:
        j = text.find("\r\n", i)
        if j < 0:
            break
        try:
            size = int(text[i:j].strip(), 16)
        except ValueError:
            break
        if size == 0:
            break
        out.append(text[j + 2:j + 2 + size])
        i = j + 2 + size + 2
    return "".join(out)


def parse_usage(proto, stream, text):
    if not text:
        return None, "empty"
    if stream:
        evs = []
        for line in text.splitlines():
            s = line.strip()
            if s.startswith("data:"):
                seg = s[5:].strip()
                if seg in ("", "[DONE]"):
                    continue
                try:
                    evs.append(json.loads(seg))
                except Exception:
                    continue
        if proto == "messages":
            merged = {}
            for o in evs:
                if not isinstance(o, dict):
                    continue
                if o.get("type") == "message_start" and isinstance(o.get("message"), dict):
                    merged.update(o["message"].get("usage") or {})
                if o.get("type") == "message_delta" and o.get("usage"):
                    merged.update(o["usage"])
            return (merged or None), "sse.message_start+delta"
        for o in reversed(evs):
            if not isinstance(o, dict):
                continue
            r = o.get("response") if isinstance(o.get("response"), dict) else None
            if r and isinstance(r.get("usage"), dict):
                return r["usage"], "sse.response.completed"
            if isinstance(o.get("usage"), dict):
                return o["usage"], "sse.chunk.usage"
        return None, "none"
    try:
        o = json.loads(text)
    except Exception:
        return None, "unparsable"
    if isinstance(o, dict) and isinstance(o.get("usage"), dict):
        return o["usage"], "body.usage"
    return None, "none"


def cache_tier_view(proto, usage):
    v = {"write_total": None, "write_5m": None, "write_1h": None,
         "read": None, "read_field_present": False,
         "input": None, "output": None, "hit_rate": None,
         "tier_fields_present": False}
    if not isinstance(usage, dict):
        return v
    if proto == "messages":
        v["input"] = usage.get("input_tokens")
        v["output"] = usage.get("output_tokens")
        v["write_total"] = usage.get("cache_creation_input_tokens")
        v["read"] = usage.get("cache_read_input_tokens")
        v["read_field_present"] = "cache_read_input_tokens" in usage
        cre = usage.get("cache_creation") or {}
        w5, w1 = cre.get("ephemeral_5m_input_tokens"), cre.get("ephemeral_1h_input_tokens")
        if w5 is None:
            w5 = usage.get("claude_cache_creation_5_m_tokens")
        if w1 is None:
            w1 = usage.get("claude_cache_creation_1_h_tokens")
        v["write_5m"], v["write_1h"] = w5, w1
    else:
        det_key = "input_tokens_details" if proto == "responses" else "prompt_tokens_details"
        det = usage.get(det_key) or {}
        v["input"] = usage.get("input_tokens", usage.get("prompt_tokens"))
        v["output"] = usage.get("output_tokens", usage.get("completion_tokens"))
        v["write_total"] = det.get("cache_write_tokens")
        if v["write_total"] is None:
            v["write_total"] = usage.get("cache_creation_input_tokens")
        v["read"] = det.get("cached_tokens")
        if v["read"] is None:
            v["read"] = usage.get("cached_tokens")
        v["read_field_present"] = ("cached_tokens" in det) or ("cached_tokens" in usage)
        cre = det.get("cache_creation") or usage.get("cache_creation") or {}
        w5, w1 = cre.get("ephemeral_5m_input_tokens"), cre.get("ephemeral_1h_input_tokens")
        if w5 is None:
            w5 = usage.get("claude_cache_creation_5_m_tokens")
        if w1 is None:
            w1 = usage.get("claude_cache_creation_1_h_tokens")
        v["write_5m"], v["write_1h"] = w5, w1
    v["tier_fields_present"] = v["write_5m"] is not None or v["write_1h"] is not None
    try:
        denom = ((v["input"] or 0) + (v["read"] or 0)) if proto == "messages" else (v["input"] or 0)
        v["hit_rate"] = round((v["read"] or 0) / denom * 100, 2) if denom else None
    except Exception:
        v["hit_rate"] = None
    return v


# ---------------------------------------------------------------------- request
def do_request(proto, stream, prompt, key, cache_control):
    t0 = time.time()
    out = {"protocol": proto, "stream": stream, "elapsed_ms": None,
           "status_line": None, "raw_head": "", "msh5": None, "msh1": None,
           "version": None, "usage": None, "usage_source": "none",
           "tier": None, "error": None, "at": datetime.now().isoformat(timespec="seconds")}
    try:
        ctx = ssl.create_default_context()
        with socket.create_connection((GW_HOST, GW_PORT), timeout=240) as s:
            with ctx.wrap_socket(s, server_hostname=GW_HOST) as ss:
                ss.sendall(build_request(proto, stream, prompt, key, cache_control))
                buf = b""
                while True:
                    try:
                        c = ss.recv(65536)
                    except socket.timeout:
                        break
                    if not c:
                        break
                    buf += c
        out["elapsed_ms"] = round((time.time() - t0) * 1000, 2)
        head, _, payload = buf.partition(b"\r\n\r\n")
        hs = head.decode("iso-8859-1")
        out["raw_head"] = hs
        out["status_line"] = hs.split("\r\n")[0] if hs else "?"
        for line in hs.split("\r\n"):
            ll = line.lower()
            if ll.startswith("msh-usage-cache-write-tokens-5m:"):
                out["msh5"] = line.split(":", 1)[1].strip()
            elif ll.startswith("msh-usage-cache-write-tokens-1h:"):
                out["msh1"] = line.split(":", 1)[1].strip()
            elif ll.startswith("x-new-api-version:"):
                out["version"] = line.split(":", 1)[1].strip()
        text = payload.decode("utf-8", errors="replace")
        if "transfer-encoding: chunked" in hs.lower():
            text = dechunk(text)
        usage, src = parse_usage(proto, stream, text)
        out["usage"], out["usage_source"] = usage, src
        out["tier"] = cache_tier_view(proto, usage)
        out["body_preview"] = text[:900]
    except Exception as e:
        out["elapsed_ms"] = round((time.time() - t0) * 1000, 2)
        out["error"] = f"{type(e).__name__}: {e}"
    return out


# ------------------------------------------------------------------------- arms
def make_arms(channels, read_points=None):
    """每个读点独占一条支线：只读一次，绝不污染 TTL。
    5m 档「命中即续期」，若同一条支线先读 270s 再读 360s，
    则 360s 命中的是刚被续期的缓存，测不出自然过期。"""
    read_points = read_points or READ_POINTS
    arms = []
    stamp = datetime.now().strftime("%m%d%H%M%S")
    for ch in channels:
        for proto in PROTOS:
            for stream in (False, True):
                mode = "S" if stream else "N"
                for tag, tname, cc in TIER_DEFS:
                    for at in read_points:
                        nonce = f"{stamp}{ch}{proto[:3]}{mode}{tag}{at}"
                        arms.append({
                            "arm": f"{ch}/{proto}/{mode}/{tag}@{at}s",
                            "tier": tag, "tier_name": tname, "read_at": at,
                            "channel": ch, "protocol": proto, "stream": stream,
                            "cache_control": dict(cc) if cc else None,
                            "nonce": nonce,
                            "prompt": build_prompt(nonce, tag), "key": None,
                            "write": None, "write_done_ts": None, "reads": [],
                        })
    return arms


def _tick():
    global _done
    with _lock:
        _done += 1
        if _done % 24 == 0 or _done == _total:
            print(f"     {_done}/{_total}  ({time.time()-_t_start:.0f}s)", flush=True)


def do_request_retry(proto, stream, prompt, key, cache_control, tries=3):
    """带重试的请求。上游偶发 5xx / 读超时若不重试，该臂的数据就永久缺失
    （表现为 usage 不可读、write=None），会被后续判定误当成「没有缓存写入」。"""
    last = None
    for i in range(tries):
        r = do_request(proto, stream, prompt, key, cache_control)
        last = r
        st = str(r.get("status_line") or "")
        ok = st.startswith("HTTP/1.1 2") and r.get("usage") is not None
        if ok:
            return r
        if st.startswith("HTTP/1.1 4") and "cache_control" in (r.get("body_preview") or ""):
            return r  # 参数级 400，重试无意义
        if i < tries - 1:
            time.sleep(3 * (i + 1))
    return last


def write_arm(a):
    """第一阶段：只做冷启动写入，记录写入完成时刻 w。"""
    w = do_request_retry(a["protocol"], a["stream"], a["prompt"], a["key"], a["cache_control"])
    a["write"] = w
    a["write_done_ts"] = time.time()
    _tick()


def read_arm(a, repeat):
    """第二阶段：在 w+read_at 复读。只读不写、不续期。"""
    at = a["read_at"]
    for i in range(repeat):
        r = do_request_retry(a["protocol"], a["stream"], a["prompt"], a["key"],
                             a["cache_control"])
        r["rep"] = i
        r["read_at"] = at
        r["since_write_s"] = round(time.time() - a["write_done_ts"], 1)
        a["reads"].append(r)
        _tick()


def run_all(arms, repeat, pool):
    """两阶段执行：先并发跑完全部冷写入，再用调度器把读取请求投到到点的臂上。

    旧版把「写入 + sleep 到读点 + 读取」塞进同一个线程，每条臂都要占住一个
    线程睡 270/360 秒；池子 160 条线程被前 160 条臂长期占用，后 128 条臂的
    冷写入被排队拖到 440s 才完成，读点窗口被严重压缩。拆成两阶段后，
    sleep 不再占用线程，全部 288 条写入能在一分钟内并发完成。"""
    # ---- 阶段一：全部冷写入
    with cf.ThreadPoolExecutor(max_workers=min(pool, len(arms))) as ex:
        list(ex.map(write_arm, arms))

    # ---- 阶段二：按各自的到点时刻调度读取
    now = time.time()
    sched = sorted(((a["write_done_ts"] or now) + a["read_at"], i, a)
                   for i, a in enumerate(arms))
    ex = cf.ThreadPoolExecutor(max_workers=min(pool * 2, max(16, len(arms))))
    futs = []
    try:
        for t_due, _, a in sched:
            gap = t_due - time.time()
            if gap > 0:
                time.sleep(gap)          # 调度线程睡眠，不占工作线程
            futs.append(ex.submit(read_arm, a, repeat))
        for f in cf.as_completed(futs):
            f.result()
    finally:
        ex.shutdown(wait=True)


def first_read(a):
    """判据只取首次读取：它会因过期而当场触发重写，第二次读取命中的是这次重写。"""
    for r in (a.get("reads") or []):
        if r.get("rep") == 0:
            return r
    return (a.get("reads") or [{}])[0]


def verdict(a):
    """以首次读取为唯一判据。旧版取全部读取的最大值，会把「重写后复读命中」
    误判成「未过期」，已在报告里推翻该口径，脚本同步修正。

    另一处易错点：读取轮若已过期，上游会当场重写，此时部分渠道（实测
    420 / 417 的 chat 协议）只回 cache_write_tokens、**完全不回 cached_tokens**。
    这种 read=None 不是「请求异常」，而是「已过期并重写」的强证据。"""
    w = a.get("write") or {}
    wt = (w.get("tier") or {}).get("write_total") or 0
    r = first_read(a)
    at = a["read_at"]
    if r.get("error") or r.get("usage") is None:
        return "请求异常", "error", "—"
    tr = r.get("tier") or {}
    read = tr.get("read")
    late = at >= TTL_5M          # 读点已越过 5m 档理论寿命
    tag_late = ("已过期" if late else "5m 档寿命内却失效，异常")
    if read is None:
        if not tr.get("read_field_present"):
            # 字段整体缺失 + 本轮报了写入量 → 过期后当场重写
            rw = tr.get("write_total") or 0
            if rw > 0:
                return (f"未命中（{tag_late}并重写 {rw}）", 
                        ("expired" if late else "expired-early"), "未命中")
            return "未命中（未回传缓存字段）", "noflag", "未命中"
        return "请求异常", "error", "—"
    if read > 0:
        return f"命中 {read}", "hit", f"命中 {read}"
    if wt == 0:
        return "冷启动未上报写入量", "nowrite", "未命中"
    return (f"未命中（{tag_late}）",
            ("expired" if late else "expired-early"), "未命中")


def main():
    global _total, _t_start
    ap = argparse.ArgumentParser()
    ap.add_argument("--channels", default=",".join(DEFAULT_CHANNELS))
    ap.add_argument("--repeat", type=int, default=2)
    ap.add_argument("--pool", type=int, default=POOL)
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--out", default=OUT,
                    help="结果落盘路径；单渠道复测时务必另指一个文件，避免覆盖全渠道数据集")
    ap.add_argument("--read-points", default=",".join(str(x) for x in READ_POINTS),
                    help="读点（秒），逗号分隔。如 900,1800 用于验证 1h 档是否真的生效")
    args = ap.parse_args()
    channels = [c.strip() for c in args.channels.split(",") if c.strip()]
    read_points = [int(x.strip()) for x in args.read_points.split(",") if x.strip()]

    base = base_key(get_admin_key())
    arms = make_arms(channels, read_points)
    for a in arms:
        a["key"] = f"{base}-{a['channel']}"
    pool = args.pool if args.pool > 0 else POOL

    print("=" * 100)
    print("kimi-k3.1-pro · 缓存档位（隐式 / 5m / 1h）实效验证")
    print("=" * 100)
    print(f"渠道     : {len(channels)} 个 — {', '.join(channels)}")
    print(f"协议     : {', '.join(PROTO_LABEL[p][0] for p in PROTOS)} × 流式/非流式")
    print(f"支线     : {len(arms)} 条 = {len(channels)} × 3 协议 × 2 模式 × 3 档位"
          f" × {len(read_points)} 读点")
    print(f"档位     : I=隐式（无 cache_control） / M=显式5m / H=显式1h")
    print(f"计时     : 每条支线独立计时，写入完成时刻 w，在 w+{read_points[0]}s 等读点复读一次")
    print(f"           （每个读点独占支线；绝不在同一支线上既读 270s 又读 360s，")
    print(f"             否则第一次命中会续期 5m 档，测不出自然过期）")
    print(f"读点重复 : {args.repeat} 次 / 读点")
    print(f"并发     : {pool} 工作线程（写入与读取分两阶段，等待不占线程）")
    print(f"请求总数 : {len(arms)} × (1 写入 + {args.repeat} 读取)"
          f" = {len(arms) * (1 + args.repeat)}")
    if args.dry_run:
        print("\n[dry-run] 仅构建，不发请求。首条支线：")
        a = arms[0]
        print(json.dumps({k: a[k] for k in ("arm", "tier_name", "channel", "protocol",
                                            "stream", "cache_control", "nonce")},
                         ensure_ascii=False, indent=2))
        print(f"\nprompt 长度：{len(a['prompt'])} 字符")
        return

    out_path = args.out
    started = datetime.now()
    _t_start = time.time()
    _total = len(arms) * (1 + args.repeat)
    print()
    run_all(arms, args.repeat, pool)

    finished = datetime.now()
    for a in arms:
        a["verdict"], a["verdict_kind"], a["hit_label"] = verdict(a)
        if MASK_KEY and a.get("key"):
            a["key"] = mask_key(a["key"])

    doc = {
        "model": MODEL,
        "gateway": f"https://{GW_HOST}",
        "channels": channels,
        "protocols": PROTOS,
        "tier_defs": [{"tag": t, "name": n, "cache_control": cc}
                      for t, n, cc in TIER_DEFS],
        "read_points": read_points,
        "timing": "per-arm: w = write done time; reads at "
                  + " / ".join(f"w+{x}s" for x in read_points),
        "repeat": args.repeat,
        "pool": pool,
        "started_at": started.isoformat(timespec="seconds"),
        "finished_at": finished.isoformat(timespec="seconds"),
        "wall_seconds": round((finished - started).total_seconds(), 1),
        "arms": arms,
    }
    json.dump(doc, open(out_path, "w", encoding="utf-8"), ensure_ascii=False, indent=1)
    print()
    print(f"已落盘：{out_path}")
    print(f"总墙钟：{doc['wall_seconds']}s")

    print()
    print("=" * 122)
    print("速览（每格：冷写入量 ｜ "
          + " ｜ ".join(f"t={at}s 命中" for at in read_points) + "）")
    print("=" * 122)
    print(f"{'渠道':<6}{'协议':<11}{'模式':<8}"
          f"{'I 隐式':>28}{'M 显式5m':>28}{'H 显式1h':>28}")
    print("-" * 122)
    idx = {}
    for a in arms:
        idx.setdefault((a["channel"], a["protocol"], a["stream"], a["tier"]), {})[a["read_at"]] = a

    def cell(grp):
        if not grp:
            return "—"
        w = None
        for at in READ_POINTS:
            a = grp.get(at)
            if a:
                w = ((a.get("write") or {}).get("tier") or {}).get("write_total")
                break

        def rd(at):
            a = grp.get(at)
            if not a or not a["reads"]:
                return "—"
            v = (first_read(a).get("tier") or {}).get("read")
            return "—" if v is None else str(v)
        return (f"{'—' if w is None else w} ｜ "
                + " ｜ ".join(rd(at) for at in read_points))

    for ch in channels:
        for p in PROTOS:
            for s in (False, True):
                print(f"{ch:<6}{p:<11}{'流式' if s else '非流式':<8}"
                      f"{cell(idx.get((ch, p, s, 'I'))):>28}"
                      f"{cell(idx.get((ch, p, s, 'M'))):>28}"
                      f"{cell(idx.get((ch, p, s, 'H'))):>28}")


if __name__ == "__main__":
    main()
