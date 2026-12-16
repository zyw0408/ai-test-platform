# -*- coding: utf-8 -*-
"""火山显式缓存（Responses API）探针 —— 渠道 453 / kimi-k3.1-pro

背景（火山方舟官方契约，https://docs.volcengine.com/docs/ark/context-cache?lang=zh）：
  - 显式缓存**只走 Responses API**，Chat / Messages 不提供该契约；
  - 开启：请求体顶层 `caching: {"type": "enabled"}`，`store` 默认 true；
  - Session 续接：下一轮继续带 `caching.type=enabled`，并用 `previous_response_id`
    传紧邻上一轮的响应 id（连续多轮建议 ≥100ms 间隔）；
  - 生命周期：`expire_at` = UTC Unix 秒，默认 创建+259200s(72h)，上限 创建+604800s(7天)，
    越界直接报错；用缓存不会重置生命周期；
  - 观测：命中只看 `usage.input_tokens_details.cached_tokens` > 0；
    平台**不返回**独立"缓存写入 token 数"，也没有 5m/1h 这种档位参数。

本探针只回答一件事：渠道 453（NewAPI type=58 → 智帧 model-relay-api.zzengine.net）
透传后，这套显式缓存链能不能用、1h 过期时刻（expire_at=now+3600）是否被接受。

用例（3 次请求；R2 未命中时才补 1 次诊断重放）：
  R1 首轮写   caching.type=enabled + expire_at=now+3600，记 id / 回显 expire_at / cached_tokens
  R2 续接读   previous_response_id=R1.id，cached_tokens 应 > 0
  R3 越界负向 expire_at=now+700000（>7 天）应被拒
  D1 诊断     仅当 R2.cached_tokens == 0 时执行：原样重放 R1（不带 caching / previous_response_id），
              用于区分「显式缓存不通」与「隐式缓存另起作用」

用法：
  python scripts/probe_453_responses_explicit_cache.py --channel 453 --model kimi-k3.1-pro
"""
import argparse
import json
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
sys.stdout.reconfigure(encoding="utf-8")

import pindu_cache_write_test as T  # noqa: E402  复用 send / 凭据 / 前缀生成

USER_TEXT = "Reply with exactly CACHE_READY."
SECOND_TEXT = "Now reply with exactly SECOND_TURN."


def post_responses(payload, key):
    url = "%s/v1/responses" % T.GATEWAY
    headers = {"Content-Type": "application/json", "Authorization": "Bearer __KEY__"}
    return T.send(url, headers, payload, key)


def view(res):
    p = res.get("parsed") or {}
    usage = (p.get("usage") or {}) if isinstance(p, dict) else {}
    det = usage.get("input_tokens_details") or {}
    echo = p.get("caching")
    err = p.get("error")
    return {
        "http": res.get("status_code"),
        "id": p.get("id") if isinstance(p, dict) else None,
        "resp_expire_at": p.get("expire_at") if isinstance(p, dict) else None,
        "caching_echo": echo.get("type") if isinstance(echo, dict) else echo,
        "input_tokens": usage.get("input_tokens"),
        "cached_tokens": det.get("cached_tokens"),
        "error_code": err.get("code") if isinstance(err, dict) else None,
        "error_msg": (err.get("message") if isinstance(err, dict) else None)
                     or res.get("error"),
        "elapsed_ms": res.get("elapsed_ms"),
        "raw_head": (res.get("raw") or "")[:600],
    }


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--channel", default="453")
    ap.add_argument("--model", default="kimi-k3.1-pro")
    ap.add_argument("--prefix-tokens", type=int, default=1200)
    ap.add_argument("--max-out", type=int, default=32)
    ap.add_argument("--out", default="reports/_probe_453_explicit_cache.json")
    a = ap.parse_args()

    T.MODEL = a.model
    key = T.pinned_key(T.get_relay_key(), a.channel)
    prefix = T.make_prefix("EXPLICIT-453-%d" % int(time.time()), seed=None,
                           target_tokens=a.prefix_tokens)
    now = int(time.time())
    expire_1h = now + 3600

    rows = []

    def show(tag, v, note=""):
        rows.append({"case": tag, "note": note, **v})
        print("%-4s %-5s %-28s %-8s %-6s %-8s %-8s %-22s %s" % (
            tag, v["http"], (v["id"] or "-")[:28], v["resp_expire_at"],
            v["input_tokens"], v["cached_tokens"], v["caching_echo"],
            (v["error_code"] or v["error_msg"] or "")[:22], note))

    print("=" * 132)
    print("渠道 %s / %s —— 火山 Responses 显式缓存探针  (expire_at=%d, now=%d)"
          % (a.channel, a.model, expire_1h, now))
    print("=" * 132)
    print("%-4s %-5s %-28s %-8s %-6s %-8s %-8s %-22s %s"
          % ("用例", "HTTP", "response.id", "expire_at", "in", "cached", "caching", "error", "备注"))
    print("-" * 132)

    first_body = {
        "model": a.model,
        "input": [{"role": "system", "content": prefix},
                  {"role": "user", "content": USER_TEXT}],
        "max_output_tokens": a.max_out,
        "store": True,
        "caching": {"type": "enabled"},
        "expire_at": expire_1h,
    }
    r1 = post_responses(first_body, key)
    v1 = view(r1)
    show("R1", v1, "首轮写 caching.type=enabled + expire_at=now+3600")

    rid = v1["id"]
    if rid and v1["http"] == 200:
        time.sleep(0.2)
        second_body = {
            "model": a.model,
            "input": [{"role": "user", "content": SECOND_TEXT}],
            "max_output_tokens": a.max_out,
            "store": True,
            "caching": {"type": "enabled"},
            "previous_response_id": rid,
            "expire_at": expire_1h,
        }
        r2 = post_responses(second_body, key)
        v2 = view(r2)
        hit = (v2["cached_tokens"] or 0) > 0
        show("R2", v2, "续接读 previous_response_id=R1.id，%s"
             % ("命中" if hit else "未命中"))

        if not hit:
            time.sleep(0.2)
            r_d = post_responses(first_body, key)
            vd = view(r_d)
            show("D1", vd, "诊断：原样重放 R1（无 caching / 无 previous_response_id）")
    else:
        print("R1 失败，跳过 R2（无法建立 Session 链）")

    bad_body = dict(first_body)
    bad_body["expire_at"] = now + 700000
    r3 = post_responses(bad_body, key)
    v3 = view(r3)
    show("R3", v3, "越界负向 expire_at=now+700000（>7 天）应被拒")

    print("-" * 132)
    print("判读：R2.cached>0 → 显式 Session 缓存链可用；R1/R2 回显 expire_at=now+3600 → 1h 过期时刻被接受；")
    print("      R3 若非 2xx（且带 expire_at 相关报错）→ 过期时间上限校验生效；")
    print("      R2 缺 id / 缺 usage.input_tokens_details → 网关层未透传 Responses 显式缓存字段。")

    out = {"channel": a.channel, "model": a.model, "gateway": T.GATEWAY,
           "now": now, "expire_1h": expire_1h,
           "prefix_tokens_target": a.prefix_tokens,
           "rows": rows}
    os.makedirs(os.path.dirname(a.out) or ".", exist_ok=True)
    with open(a.out, "w", encoding="utf-8") as f:
        json.dump(out, f, ensure_ascii=False, indent=1)
    print("\n已落盘：%s" % a.out)


if __name__ == "__main__":
    main()
