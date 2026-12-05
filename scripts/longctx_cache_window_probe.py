#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
脚本名称: longctx_cache_window_probe.py
功能描述: 超大上下文 + 缓存命中 是否豁免上下文窗口 —— 渠道 319(kimi-k3) 专项探针

要回答的三个问题
----------------
  Q1  输入超过窗口（kimi-k3 官方 1,048,576）时，网关/上游是哪一层拒绝、错误文本是什么？
  Q2  同一份**逐字节相同**的越界请求连发两次：第一次 400，第二次会不会因「第一轮已把
      上下文写进缓存」而放行（用户假设）？会的话 cached_tokens 是多少？
  Q3  反过来做干净因果：先在**窗口内**（1.00M token）成功一发把前缀缓存坐实，再在同一
      前缀后面接长到越界 —— 命中缓存后这次越界请求是否被放行？

设计约束（来自既往实测，见 reports/2026-11/exit_v16_README.md）
----------------------------------------------------------------
  * kimi-k3 上下文窗口 1,048,576；**请求体上限 8 MiB**。所以 >1M token 只能用高密度
    文本（汉字 ≈ 3 字节/字）才塞得进 8 MiB；英文单词会在 ~1.2M token 处撞 8 MiB。
  * 因此先发一次小标定请求，量出「字/ token」，再按比率反推每档需要的字符数；
    若推算出的 body 超过 --max-body-mib，自动缩短并在结果里标 body_capped=true。
  * 三档各自独立 nonce + 独立洗牌种子（不共用前缀，避免互相借缓存）；
    同一档的 P1/P2 **必须逐字节相同**，这才是"前缀不变"。

采集
----
  每次请求落：HTTP 状态 / 耗时 / 全部含 cache 的响应头 / usage 原文 / 错误文本 /
  错误层级判定（窗口 / 预扣费 / body 超限 / 安全 / 限流 / 其他）。

用法
----
    python scripts/longctx_cache_window_probe.py --self-test
    python scripts/longctx_cache_window_probe.py --dry-run
    python scripts/longctx_cache_window_probe.py --channels 319 166
    python scripts/longctx_cache_window_probe.py --channels 319 --targets 1050000,1200000,1350000
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import random
import re
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

try:
    import site_creds
except Exception:  # pragma: no cover
    site_creds = None

GATEWAY_DEFAULT = "https://pinducloud.com.cn"
MODEL_DEFAULT = "kimi-k3"
WINDOW = 1048576
MAX_BODY_MIB_DEFAULT = 7.6      # 官方 8 MiB 留 0.4 MiB 给 JSON 结构与请求头
USER_TEXT = "请只回答数字 1，不要解释，不要思考过程。"
MAX_OUT = 16
RETRY_CODES = (429, 500, 502, 503, 504)
MAX_ATTEMPTS = 3
TTLS = {"mode": "implicit", "ttl": "5m"}

# 汉字池：高 token 密度（≈3 字节/字，≈1 字/token 量级），且连续随机汉字几乎无实义，
# 既不容易被内容安全拦截，也不会命中历史缓存。
_HAN = (
    "的一是在不了有和人这中大为上个国我以要他时来用们生到作地于出就分对成会可主发年动同工"
    "也能下过子说产种面而方后多定行学法所民得经十三之进着等部度家电力里如水化高自二理起小"
    "物现实加量都两体制机当使点从业本去把性好应开它合还因由其些然前外天政四日那社义事平形"
    "相全表间样与关各重新线内数正心反你明看原又么利比或但质气第向道命此变条只没结解问意建"
    "月公无系军很情者最立代想已通并提直题党程展五果料象员革位入常文总次品式活设及管特件长"
    "求老头基资边流路级少图山统接知较将组见计别她手角期根论运农指几九区强放决西被干做必战"
    "先回则任取据处府究给色光门即保治北造百规热领七海口东导器压志世金增争济阶油思术极交受"
    "联什认六共权收证改清己美再采转更单风切打白教速花带安场身车例真务具万每目至达走积示议"
    "声报斗完类八离华名确才科张信马节话米整空元况今集温传土许步群广石记需段研界拉林律叫且"
    "观越织装影算低持音众书布复容儿须际商非验连断深难近矿千周委素技备半办青省列习响约支般"
    "史感劳便团往酸历市克何除消构称太准精值号率族维划选标写存候毛亲快效斯院查江型眼王按格"
    "养易置派层片始却专状育厂京识适属圆包火住调满县局照参红细引听该铁价严龙飞"
)


# --------------------------------------------------------------------- 凭据
def get_relay_key() -> str:
    """与 workspace 其他探针一致：site_creds 优先，其次环境变量 / 注册表。"""
    if site_creds is not None:
        try:
            k = site_creds.resolve("cn", "token")
            if k:
                return k
        except Exception:
            pass
    for name in ("PINDU_CN_TOKEN", "NEWAPI_ADMIN_KEY", "NEWAPI_KEY"):
        v = os.environ.get(name)
        if v:
            return v.strip()
    try:
        import winreg
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Environment") as reg:
            for name in ("PINDU_CN_TOKEN", "NEWAPI_ADMIN_KEY"):
                try:
                    v, _ = winreg.QueryValueEx(reg, name)
                    if v:
                        return v.strip()
                except OSError:
                    pass
    except Exception:
        pass
    raise RuntimeError("未找到 relay Key（PINDU_CN_TOKEN / NEWAPI_ADMIN_KEY）")


def pinned_key(raw: str, channel: str) -> str:
    """sk-xxx-<渠道号>：NewAPI 钉住渠道。"""
    base = (raw or "").strip()
    parts = base.split("-")
    if len(parts) >= 3 and parts[-1].isdigit():
        base = "-".join(parts[:-1])
    return "%s-%s" % (base, channel)


def mask_key(k: str) -> str:
    tail = k.rsplit("-", 1)[-1] if "-" in k else ""
    return "<masked>-%s" % tail if tail else "<masked>"


# ------------------------------------------------------------------ 文本生成
def build_filler(seed: int, n_chars: int) -> str:
    """按种子生成 n_chars 个汉字，每 200 字换行（换行不参与语义，只降低"乱码"观感）。"""
    rnd = random.Random(seed)
    chars = rnd.choices(_HAN, k=n_chars)
    return "\n".join("".join(chars[i:i + 200]) for i in range(0, n_chars, 200))


def build_body(model: str, system_text: str, user_text: str = USER_TEXT) -> bytes:
    payload = {
        "model": model,
        "messages": [
            {"role": "system", "content": system_text},
            {"role": "user", "content": user_text},
        ],
        "max_completion_tokens": MAX_OUT,
        "reasoning_effort": "low",
        "stream": False,
        "prompt_cache_options": dict(TTLS),
    }
    return json.dumps(payload, ensure_ascii=False).encode("utf-8")


# ---------------------------------------------------------------------- HTTP
def classify(text: str, status) -> str:
    t = (text or "").lower()
    # 319 网关自己的 token 估算闸门（"本次请求约 N tokens，超过单次上限"）
    if "超过单次上限" in t or "单次上限" in t:
        return "gateway-token-guard(网关估算闸门)"
    if "no available channel" in t or "无可用渠道" in t or "distributor" in t:
        return "gateway-route(渠道路由坍塌)"
    if "context" in t and ("length" in t or "window" in t or "exceed" in t):
        return "upstream(上下文超限)"
    if "1048576" in t or "1048577" in t:
        return "upstream(上下文超限)"
    if "exceeds limit" in t and "message size" in t:
        return "upstream(body 字节超限)"
    if "insufficient_user_quota" in t or "预扣费" in t or "quota" in t and "insufficient" in t:
        return "gateway-billing(预扣费/配额)"
    if status == 413 or "request body" in t and "large" in t or "too large" in t:
        return "gateway(body 超限)"
    if "sensitive" in t or "content policy" in t or "审核" in t or "moderation" in t:
        return "safety(内容审核)"
    if status == 429:
        return "gateway(限流 429)"
    if status == 200:
        return "ok"
    return "其他"


def post(url: str, key: str, body: bytes, timeout: float) -> dict:
    headers = {
        "Content-Type": "application/json",
        "Authorization": "Bearer " + key,
        "User-Agent": "dsh-longctx-cache-probe",
    }
    out = {"status": None, "elapsed_s": None, "error": None, "attempts": 0,
           "raw_head": "", "usage": None, "cache_headers": {}, "all_headers": {}}
    for i in range(MAX_ATTEMPTS):
        out["attempts"] = i + 1
        req = urllib.request.Request(url, headers=headers, data=body)
        t0 = time.time()
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                out["status"] = resp.status
                raw = resp.read().decode("utf-8", errors="replace")
                hdrs = dict(resp.headers.items())
        except urllib.error.HTTPError as e:
            out["status"] = e.code
            try:
                raw = e.read().decode("utf-8", errors="replace")
            except Exception:
                raw = ""
            try:
                hdrs = dict(e.headers.items())
            except Exception:
                hdrs = {}
        except Exception as e:
            out["error"] = "%s: %s" % (type(e).__name__, e)
            out["elapsed_s"] = round(time.time() - t0, 2)
            if i < MAX_ATTEMPTS - 1:
                time.sleep(3 * (i + 1))
                continue
            out["layer"] = classify(out["error"] or "", None)
            return out
        out["elapsed_s"] = round(time.time() - t0, 2)
        out["all_headers"] = hdrs
        out["cache_headers"] = {k: v for k, v in hdrs.items()
                                if "cache" in k.lower() or k.lower().startswith("msh-")}
        out["raw_head"] = raw[:600]
        try:
            parsed = json.loads(raw)
            if isinstance(parsed, dict):
                out["usage"] = parsed.get("usage")
        except Exception:
            pass
        out["layer"] = classify(raw, out["status"])
        if out["status"] in RETRY_CODES and i < MAX_ATTEMPTS - 1:
            time.sleep(min(6 * (i + 1), 20))
            continue
        return out
    return out


# --------------------------------------------------------------------- 判定
def cached_of(res: dict) -> int:
    u = res.get("usage") or {}
    det = u.get("prompt_tokens_details") or {}
    for v in (det.get("cached_tokens"), u.get("cached_tokens"),
              u.get("cache_read_input_tokens")):
        if isinstance(v, int):
            return v
    return 0


def prompt_of(res: dict) -> int:
    u = res.get("usage") or {}
    for k in ("prompt_tokens", "input_tokens"):
        v = u.get(k)
        if isinstance(v, int):
            return v
    return 0


def judge_cross(p1: dict, p2: dict) -> dict:
    s1, s2 = p1.get("status"), p2.get("status")
    c2 = cached_of(p2)
    if s1 == 200:
        verdict = "该档未触发窗口拒绝（p1 直接 200，窗口占用未超限或上游截断）"
        label = "no-window-reject"
    elif s1 == 400 and s2 == 200:
        label = "cache-bypass"
        verdict = "p1 400 → p2 200：同字节重发被放行" + (
            "，且 cached=%d（强证据：越界部分由缓存命中吸收）" % c2 if c2 else
            "，但 cached=0（放行原因不是缓存，需查路由/重试）")
    elif s1 == 400 and s2 == 400:
        label = "hard-window-limit"
        verdict = "p1 400 且 p2 400：窗口是硬限，缓存命中不改变输入总长度"
    else:
        label = "other"
        verdict = "p1=%s p2=%s，非预期组合" % (s1, s2)
    return {"label": label, "verdict": verdict,
            "p1_status": s1, "p2_status": s2,
            "p1_layer": p1.get("layer"), "p2_layer": p2.get("layer"),
            "p2_cached": c2, "p2_prompt": prompt_of(p2)}


def judge_warm(w1: dict, w2: dict) -> dict:
    s1, s2 = w1.get("status"), w2.get("status")
    c2, p2 = cached_of(w2), prompt_of(w2)
    base = prompt_of(w1)
    if s1 != 200:
        return {"label": "warm-failed",
                "verdict": "窗口内预热那一发没成功（%s / %s），因果链不成立" % (s1, w1.get("layer"))}
    if s2 == 200 and c2 > 0:
        return {"label": "warm-cache-rescues",
                "verdict": "窗口内预热成功 → 同前缀追加到越界后仍 200，命中 %d/%d（%.1f%%）："
                           "缓存命中确实把越界请求放行了" % (c2, p2, c2 * 100.0 / p2 if p2 else 0)}
    if s2 == 200 and c2 == 0:
        return {"label": "warm-200-no-cache",
                "verdict": "越界那一发 200 但 cached=0：放行与缓存无关（须查是否被截断）"}
    return {"label": "warm-cache-no-rescue",
            "verdict": "预热成功（%d token）但越界那一发仍 %s：命中缓存也不豁免窗口" % (base, s2)}


# ------------------------------------------------------------------ 标定
def calibrate(url: str, key: str, model: str, timeout: float, n_chars: int = 40000) -> dict:
    """量出「字符 / token」。

    注意 ratio 的方向：ratio = chars ÷ tokens（>1 表示 1 token 吃多个字）。
    要凑 tgt token，需要的字符数 = tgt × ratio；反之 token ≈ chars ÷ ratio。
    曾经把这两步都写反（乘写成除、除写成乘），导致实际输入只有目标的 93%。
    """
    nonce = "校准前缀水位-%d" % (int(time.time()) % 100000)
    text = "会话编号 %s。\n%s" % (nonce, build_filler(20260101, n_chars))
    body = build_body(model, text, "回复 1")
    r = post(url, key, body, timeout)
    pt = prompt_of(r)
    ratio = (len(text) / pt) if pt else None
    return {"status": r["status"], "chars": len(text), "prompt_tokens": pt,
            "chars_per_token": round(ratio, 4) if ratio else None,
            "body_bytes": len(body), "layer": r.get("layer"),
            "raw_head": r.get("raw_head", "")[:200]}


def build_sized(model: str, tgt_tokens: int, ratio: float, seed: int,
                nonce: str, room: int):
    """按 tokens 目标 + 字符/token 比率造 (sys_text, body, capped)。

    need = tgt × ratio  —— 目标是 token，比率是「字/token」，所以是乘。
    """
    need = max(int(tgt_tokens * ratio), 1000)
    capped = False
    while True:
        filler = build_filler(seed, need)
        sys_text = "会话编号 %s。\n%s" % (nonce, filler)
        body = build_body(model, sys_text)
        if len(body) <= room or need < 1000:
            return sys_text, body, capped
        need = int(need * room / len(body) * 0.98)
        capped = True


# ------------------------------------------------------------------ 单渠道
def run_channel(ch, model, targets, args, raw_key, out_rows):
    url = args.gateway.rstrip("/") + "/v1/chat/completions"
    key = pinned_key(raw_key, ch)
    room = int(args.max_body_mib * 1024 * 1024)
    print("\n" + "=" * 78)
    print("渠道 %s · %s · 窗口 %d · body 上限 %.1f MiB" % (ch, model, args.window, args.max_body_mib))
    print("=" * 78)

    cal = calibrate(url, key, model, args.timeout)
    cpt = cal.get("chars_per_token")
    if not cpt or cpt <= 0:
        cpt = 1.3
        cal["fallback_ratio_used"] = cpt
        print("[标定] 失败，回落 chars/token=%.2f（%s）" % (cpt, cal.get("layer")))
    else:
        print("[标定] %d 字 → %d token，chars/token=%.3f"
              % (cal["chars"], cal["prompt_tokens"], cpt))
    out_rows.append({"channel": ch, "kind": "calibration", **cal})

    # ---------- 越界臂：每档 P1 / P2 逐字节相同 ----------
    for tgt in targets:
        seed = int(hashlib.sha256(("%s-%d" % (ch, tgt)).encode()).hexdigest()[:8], 16)
        nonce = "longctx-%s-%d-%d" % (ch, tgt, seed % 100000)
        sys_text, body, capped = build_sized(model, tgt, cpt, seed, nonce, room)
        est_tokens = int(len(sys_text) / cpt)          # chars ÷ (chars/token) = token
        bh = hashlib.sha256(body).hexdigest()[:16]
        arm = {"channel": ch, "kind": "cross", "target_tokens": tgt,
               "est_tokens": est_tokens, "chars": len(sys_text),
               "body_bytes": len(body), "body_mib": round(len(body) / 1048576.0, 3),
               "body_sha": bh, "body_capped": capped,
               "nonce": nonce, "nonce_head": sys_text[:80]}
        print("\n[%s] 目标 %d token · 估 %d · body %.2f MiB%s"
              % (nonce, tgt, est_tokens, len(body) / 1048576.0,
                 "（已按 %.1f MiB 上限缩短）" % args.max_body_mib if capped else ""))
        for tag in ("p1", "p2"):
            r = post(url, key, body, args.timeout)
            arm[tag] = r
            print("   %s HTTP=%-5s %6.1fs cached=%-9s layer=%s"
                  % (tag.upper(), r.get("status"), r.get("elapsed_s") or 0,
                     cached_of(r), r.get("layer")))
            if r.get("status") not in (200,) and r.get("raw_head"):
                print("        %s" % r["raw_head"][:180].replace("\n", " "))
        arm["judge"] = judge_cross(arm["p1"], arm["p2"])
        print("   => %s：%s" % (arm["judge"]["label"], arm["judge"]["verdict"]))
        out_rows.append(arm)

    # ---------- 预热臂：窗口内预热 → 同前缀追加到越界 ----------
    if args.warm_arm:
        seed = int(hashlib.sha256(("%s-warm" % ch).encode()).hexdigest()[:8], 16)
        nonce = "longctx-%s-warm-%d" % (ch, seed % 100000)
        base_sys, b1, base_capped = build_sized(
            model, args.warm_prefix, cpt, seed, nonce, room)
        tail_tokens = max(args.warm_total - args.warm_prefix, 1000)
        tail_chars = max(int(tail_tokens * cpt), 1000)
        tail_filler = build_filler(seed + 1, tail_chars)
        big_sys = base_sys + "\n" + tail_filler
        b2 = build_body(model, big_sys)
        if len(b2) > room:                      # 追加后超预算，等比缩尾巴
            tail_chars = int(tail_chars * room / len(b2) * 0.98)
            tail_filler = build_filler(seed + 1, tail_chars)
            big_sys = base_sys + "\n" + tail_filler
            b2 = build_body(model, big_sys)
        warm = {"channel": ch, "kind": "warm",
                "prefix_target": args.warm_prefix, "total_target": args.warm_total,
                "prefix_est_tokens": int(len(base_sys) / cpt),
                "total_est_tokens": int(len(big_sys) / cpt),
                "w1_body_mib": round(len(b1) / 1048576.0, 3),
                "w2_body_mib": round(len(b2) / 1048576.0, 3),
                "body_capped": base_capped or len(b2) > room,
                "nonce": nonce, "nonce_head": base_sys[:80]}
        print("\n[预热臂 %s] 先窗口内 %d token 成功一发，再同前缀追加到 %d token"
              % (nonce, warm["prefix_est_tokens"], warm["total_est_tokens"]))
        for tag, bd in (("w1", b1), ("w2", b2)):
            r = post(url, key, bd, args.timeout)
            warm[tag] = r
            print("   %s HTTP=%-5s %6.1fs prompt=%-9s cached=%-9s layer=%s"
                  % (tag.upper(), r.get("status"), r.get("elapsed_s") or 0,
                     prompt_of(r), cached_of(r), r.get("layer")))
            if r.get("status") != 200 and r.get("raw_head"):
                print("        %s" % r["raw_head"][:180].replace("\n", " "))
        warm["judge"] = judge_warm(warm["w1"], warm["w2"])
        print("   => %s：%s" % (warm["judge"]["label"], warm["judge"]["verdict"]))
        out_rows.append(warm)


# ------------------------------------------------------------------ 自检
def self_test() -> int:
    ok = True

    def chk(name, cond, extra=""):
        nonlocal ok
        print("  %-46s %s %s" % (name, "PASS" if cond else "FAIL", extra))
        ok = ok and bool(cond)

    print("自检 1：filler 生成")
    f = build_filler(1, 5000)
    chk("长度准确", len(f.replace("\n", "")) == 5000, "len=%d" % len(f.replace("\n", "")))
    chk("同种子可复现", build_filler(1, 5000) == f)
    chk("异种子可区分", build_filler(2, 5000) != f)

    print("自检 2：body 结构与字节")
    b = build_body("kimi-k3", "会话编号 t。\n" + f)
    d = json.loads(b.decode("utf-8"))
    chk("model 正确", d["model"] == "kimi-k3")
    chk("system 装前缀", d["messages"][0]["role"] == "system")
    chk("prompt_cache_options 5m", d["prompt_cache_options"] == TTLS)
    chk("汉字按 3 字节", len(b) > 5000 * 3 * 0.9, "bytes=%d" % len(b))

    print("自检 3：错误分层")
    chk("上下文超限", classify("This model's context length is 1048576", 400) == "upstream(上下文超限)")
    chk("预扣费", classify("insufficient_user_quota", 403) == "gateway-billing(预扣费/配额)")
    chk("body 超限", classify("request body too large", 413) == "gateway(body 超限)")
    chk("安全审核", classify("content blocked by sensitive filter", 400) == "safety(内容审核)")
    chk("限流", classify("", 429) == "gateway(限流 429)")
    chk("成功", classify("{}", 200) == "ok")

    print("自检 4：结果解读")
    j = judge_cross({"status": 400, "layer": "upstream(上下文超限)"}, {"status": 400, "usage": None})
    chk("双 400 判硬限", j["label"] == "hard-window-limit")
    j = judge_cross({"status": 400}, {"status": 200, "usage": {"prompt_tokens": 1350000,
                                                              "prompt_tokens_details": {"cached_tokens": 1200000}}})
    chk("400→200 且命中判 bypass", j["label"] == "cache-bypass" and j["p2_cached"] == 1200000)
    j = judge_warm({"status": 200, "usage": {"prompt_tokens": 1000000}},
                   {"status": 400})
    chk("预热成功但越界仍 400", j["label"] == "warm-cache-no-rescue")
    j = judge_warm({"status": 200, "usage": {"prompt_tokens": 1000000}},
                   {"status": 200, "usage": {"prompt_tokens": 1350000,
                                             "prompt_tokens_details": {"cached_tokens": 1000000}}})
    chk("预热+命中放行", j["label"] == "warm-cache-rescues")

    print("自检 5：字符↔token 换算方向（曾经写反，实际只送到达标的 93%）")
    # ratio = chars/token。1.045 表示 1 token ≈ 1.045 字。
    ratio = 1.045
    sys_text, body, capped = build_sized("kimi-k3", 1_000_000, ratio, 7, "t", 10 ** 9)
    n_chars = len(sys_text)
    # filler 每 200 字插一个换行，换行也算字符，所以 n_chars ≈ need × 1.005 + nonce
    chk("字符数 = 目标×比率（乘，不是除）",
        1_045_000 * 1.004 < n_chars < 1_045_000 * 1.007, "chars=%d" % n_chars)
    back = n_chars / ratio
    chk("反算 token 回到目标 ±1%",
        abs(back - 1_000_000) / 1_000_000 < 0.01, "back=%.0f" % back)

    # 关键回归：错写成「除」只送出 1/cpt² ≈ 91% 的量 —— 正是实测 93.2% 的来源
    wrong_chars = 1_000_000 / ratio
    chk("错误写法（除）只送出 ~91%",
        0.90 < wrong_chars / n_chars < 0.93,
        "wrong=%.0f / right=%d = %.3f" % (wrong_chars, n_chars, wrong_chars / n_chars))

    # 双重反向：need 用除、est 用乘，两错相消 → 报表看着达标，实际没达标。
    # 必须能识别出「估值≈目标，但实物只有 94%」这个组合。
    old_est = int(wrong_chars * ratio)          # 旧代码的 est_tokens 写法
    chk("旧估值看似达标",
        abs(old_est - 1_000_000) / 1_000_000 < 0.01, "old_est=%d" % old_est)
    chk("但实物只有 94%", wrong_chars < n_chars * 0.96,
        "over_delivered=%.3f" % (wrong_chars / n_chars))

    print("自检 6：body 上限缩短")
    sys_text2, body2, capped2 = build_sized("kimi-k3", 2_000_000, ratio, 9, "t2", 2 * 1024 * 1024)
    chk("超预算时标记 capped", capped2)
    chk("缩短后 body 不超上限", len(body2) <= 2 * 1024 * 1024, "bytes=%d" % len(body2))

    print("自检 7：319 特有错误分层")
    chk("网关估算闸门",
        classify("请求上下文超限：本次请求约 5941962 tokens，超过单次上限 1500000 tokens", 400)
        == "gateway-token-guard(网关估算闸门)")
    chk("路由坍塌",
        classify("分组 default 下模型 kimi-k3-w-xinjie 无可用渠道（distributor）", 400)
        == "gateway-route(渠道路由坍塌)")
    chk("字节墙",
        classify("Invalid request: total message size 16777221 exceeds limit 16777216", 400)
        == "upstream(body 字节超限)")

    print("自检 8：字节预算换算")
    for tgt in (1050000, 1540648, 1652764):
        for cpt in (1.045, 1.3, 1.6):
            mb = tgt * cpt * 3 / 1048576.0
            print("      目标 %d token · chars/token=%.3f → 约 %.2f MiB%s"
                  % (tgt, cpt, mb, "  ⚠ 超上限，会被缩短" if mb > 7.6 else ""))

    print("\nSELF-TEST %s" % ("PASS" if ok else "FAIL"))
    return 0 if ok else 1


# -------------------------------------------------------------------- main
def main() -> int:
    ap = argparse.ArgumentParser(description="超大上下文 + 缓存命中 是否豁免窗口")
    ap.add_argument("--channels", nargs="+", default=["319"])
    ap.add_argument("--model", default=MODEL_DEFAULT)
    ap.add_argument("--targets", default="1050000,1200000,1350000",
                    help="越界档位（token，逗号分隔）")
    ap.add_argument("--window", type=int, default=WINDOW)
    ap.add_argument("--warm-prefix", type=int, default=1000000,
                    help="预热臂的窗口内前缀 token")
    ap.add_argument("--warm-total", type=int, default=1350000,
                    help="预热臂追加后的总量 token")
    ap.add_argument("--no-warm-arm", dest="warm_arm", action="store_false")
    ap.add_argument("--max-body-mib", type=float, default=MAX_BODY_MIB_DEFAULT)
    ap.add_argument("--gateway", default=GATEWAY_DEFAULT)
    ap.add_argument("--timeout", type=float, default=900.0)
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--self-test", action="store_true")
    ap.add_argument("--out", default=None)
    args = ap.parse_args()

    if args.self_test:
        return self_test()

    targets = [int(x) for x in str(args.targets).replace(" ", "").split(",") if x]
    reqs = len(args.channels) * (1 + 2 * len(targets) + (2 if args.warm_arm else 0))
    print("计划：渠道 %s · %s · 档位 %s · 预热臂 %s"
          % (",".join(args.channels), args.model, targets, "开" if args.warm_arm else "关"))
    print("      预计请求 %d 次（含 %d 次标定）" % (reqs, len(args.channels)))
    print("      窗口 %d · 最优输入合计约 %.2fM token/渠道"
          % (args.window, (sum(targets) * 2 + (args.warm_prefix + args.warm_total)) / 1e6))
    if args.dry_run:
        print("\n[dry-run] 未发送任何请求。")
        return 0

    raw_key = get_relay_key()
    print("Key %s" % mask_key(raw_key))

    rows: list = []
    t_all = time.time()
    for ch in args.channels:
        run_channel(ch, args.model, targets, args, raw_key, rows)
    dur = round(time.time() - t_all, 1)

    out = {
        "meta": {
            "suite": "超大上下文 + 缓存命中 是否豁免窗口",
            "gateway": args.gateway,
            "model": args.model,
            "channels": args.channels,
            "targets": targets,
            "window": args.window,
            "warm_arm": {"prefix": args.warm_prefix, "total": args.warm_total}
            if args.warm_arm else None,
            "max_body_mib": args.max_body_mib,
            "started_at": time.strftime("%Y-%m-%d %H:%M:%S",
                                        time.localtime(t_all)),
            "duration_s": dur,
            "requests": reqs,
            "key": "<masked>",
        },
        "rows": rows,
    }
    out_path = args.out or str(ROOT / "reports" /
                               ("_longctx_cache_window_%s.json" % "_".join(args.channels)))
    Path(out_path).parent.mkdir(parents=True, exist_ok=True)
    Path(out_path).write_text(json.dumps(out, ensure_ascii=False, indent=2), encoding="utf-8")

    print("\n" + "=" * 78)
    print("汇总（%d 请求，%.1fs）" % (reqs, dur))
    for r in rows:
        if r.get("kind") == "calibration":
            print("  [标定] 渠道 %s  chars/token=%s" % (r["channel"], r.get("chars_per_token")))
        elif r.get("kind") == "cross":
            j = r["judge"]
            print("  [越界 %-8s] 目标 %d · 估 %d · p1=%s p2=%s cached=%d → %s"
                  % (r["channel"], r["target_tokens"], r["est_tokens"],
                     j["p1_status"], j["p2_status"], j["p2_cached"], j["label"]))
        elif r.get("kind") == "warm":
            j = r["judge"]
            print("  [预热 %-8s] %d → %d · w1=%s w2=%s cached=%d → %s"
                  % (r["channel"], r["est"] if "est" in r else r["prefix_est_tokens"],
                     r["total_est_tokens"], r["w1"].get("status"), r["w2"].get("status"),
                     cached_of(r["w2"]), j["label"]))
    print("\n落盘 %s" % out_path)
    return 0


if __name__ == "__main__":
    sys.exit(main())
