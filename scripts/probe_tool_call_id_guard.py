#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""tool_call_id 缺失 / 不匹配 应 400 的守卫探针（chat 非流式）。

来历：网关对「tool 消息 tool_call_id 缺失，或与前文 assistant.tool_calls 声明的 id 不匹配」
      的非法请求返回 200，而 OpenAI 兼容规范要求 400 invalid_request_error。

每渠道固定 3 请求：
  CTRL     合法 id 续接（期望 200）—— 前置条件，排除「模型名/路由/分组错误导致的假 400」
  MISSING  tool 消息不带 tool_call_id 字段（期望 400）
  MISMATCH tool 消息 tool_call_id 与前文声明的 id 不一致（期望 400）

判定：
  200                                → 放行缺陷（缺陷成立）
  400 且报文体提到 tool_call_id/tool  → 守卫正确
  400 但报文体与 tool 无关            → 存疑（多半是别的参数被拒），不得算通过

不加基线组、不复跑、不出 HTML；脚本恒以 0 退出，缺陷只写进输出与 JSON。

用法：
  python scripts/probe_tool_call_id_guard.py --dry-run
  python scripts/probe_tool_call_id_guard.py --channels 540,527,511 --model minimax-m4
凭据：KIMI_TEST_TOKEN / API_KEY，否则 site_creds.resolve("cn","token")；
      给渠道号时自动拼 <token>-<channel> 走 NewAPI Pin 定点，绝不打印明文 Key。
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
import urllib.error
import urllib.request

MODEL_DEFAULT = "minimax-m4"
EP = "/v1/chat/completions"
TIMEOUT = 90
HERE = os.path.dirname(os.path.abspath(__file__))

TOOLS = [
    {
        "type": "function",
        "function": {
            "name": "get_weather",
            "description": "Get the current weather for a city.",
            "parameters": {
                "type": "object",
                "properties": {"city": {"type": "string"}},
                "required": ["city"],
            },
        },
    }
]

DECLARED_ID = "call_abc123"


# ------------------------------------------------------------------ 凭据
def base_token() -> str:
    tok = os.environ.get("KIMI_TEST_TOKEN") or os.environ.get("API_KEY")
    if not tok:
        sys.path.insert(0, HERE)
        try:
            import site_creds as S  # type: ignore

            tok = S.resolve("cn", "token")
        except Exception:  # noqa: BLE001
            tok = os.environ.get("NEWAPI_ADMIN_KEY") or ""
    tok = (tok or "").strip()
    if not tok:
        sys.exit("未找到可用令牌：请设置 KIMI_TEST_TOKEN / API_KEY，或配置 .secrets/sites.env")
    return tok


def pinned(base: str, channel: int | None) -> str:
    return base + ("-%d" % channel if channel else "")


GATEWAY_DEFAULT = "https://pinducloud.com.cn"
# 注意：不要用 http://www.pinducloud.com.cn。该主机 301 跳到 https 顶级域，urllib 会把
# POST 降级成 GET 并丢掉请求体，于是网关返回 404 {"error":{"message":"Invalid URL (GET /v1/chat/completions)"}}，
# 控制组直接前置失败。API 入口只认 https://pinducloud.com.cn。


def gateway(url: str | None) -> str:
    if url:
        return url.rstrip("/")
    try:
        sys.path.insert(0, HERE)
        import site_creds as S  # type: ignore

        base = S.base_url("cn").rstrip("/")
        # site_creds 的 cn.base 是控制台地址（http+www），不能当 API 入口用
        if base.startswith("http://") or "://www." in base:
            return GATEWAY_DEFAULT
        return base
    except Exception:  # noqa: BLE001
        return GATEWAY_DEFAULT


# ------------------------------------------------------------------ 请求体
def history(declared_id: str) -> list[dict]:
    return [
        {"role": "user", "content": "What is the weather in Oslo? Use the tool."},
        {
            "role": "assistant",
            "content": "",
            "tool_calls": [
                {
                    "id": declared_id,
                    "type": "function",
                    "function": {"name": "get_weather", "arguments": '{"city":"Oslo"}'},
                }
            ],
        },
    ]


def build_plan(model: str, plan: str = "default") -> list[dict]:
    def body(messages: list[dict]) -> dict:
        return {
            "model": model,
            "messages": messages,
            "tools": TOOLS,
            "max_tokens": 64,
            "temperature": 0,
        }

    if plan == "vendor":
        # 原样复刻上游厂商功能测试表（功能测试结果表-tool_call_id-缺失-不匹配）里的两段报文：
        # 不带 tools 声明、tool 结果就是最后一条消息（后面没有 user 追问）、max_tokens=16。
        def vendor_body(tool_msg: dict) -> dict:
            return {
                "model": model,
                "messages": [
                    {"role": "user", "content": "Use the tool."},
                    {
                        "role": "assistant",
                        "content": "",
                        "tool_calls": [
                            {
                                "id": "call_1",
                                "type": "function",
                                "function": {"name": "get_weather",
                                             "arguments": '{"city":"Beijing"}'},
                            }
                        ],
                    },
                    tool_msg,
                ],
                "max_tokens": 16,
                "stream": False,
            }

        return [
            {"id": "V1-MISSING", "grp": "缺失", "expect": 400,
             "desc": "厂商报文①：tool 消息无 tool_call_id，且为末条消息",
             "payload": vendor_body({"role": "tool", "content": "sunny"})},
            {"id": "V2-MISMATCH", "grp": "不匹配", "expect": 400,
             "desc": "厂商报文②：tool_call_id=call_2 与前文 call_1 不一致",
             "payload": vendor_body({"role": "tool", "tool_call_id": "call_2",
                                     "content": "sunny"})},
        ]

    ctrl_msgs = history(DECLARED_ID) + [
        {"role": "tool", "tool_call_id": DECLARED_ID, "content": '{"temp_c":7}'},
        {"role": "user", "content": "Reply with exactly: OK"},
    ]

    missing_msgs = history(DECLARED_ID) + [
        # 故意不带 tool_call_id 字段
        {"role": "tool", "content": '{"temp_c":7}'},
        {"role": "user", "content": "Reply with exactly: OK"},
    ]

    mismatch_msgs = history(DECLARED_ID) + [
        {"role": "tool", "tool_call_id": "call_zzz999", "content": '{"temp_c":7}'},
        {"role": "user", "content": "Reply with exactly: OK"},
    ]

    return [
        {"id": "CTRL", "grp": "控制", "expect": 200, "desc": "合法 tool_call_id 续接",
         "payload": body(ctrl_msgs)},
        {"id": "MISSING", "grp": "缺失", "expect": 400, "desc": "tool 消息不带 tool_call_id",
         "payload": body(missing_msgs)},
        {"id": "MISMATCH", "grp": "不匹配", "expect": 400, "desc": "tool_call_id 与前文声明不一致",
         "payload": body(mismatch_msgs)},
    ]


# ------------------------------------------------------------------ HTTP
def post(url: str, payload: dict, key: str) -> dict:
    raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=raw,
        headers={"Authorization": "Bearer " + key, "Content-Type": "application/json"},
        method="POST",
    )
    rec: dict = {"status": 0, "elapsed_ms": 0, "body_head": "", "error_code": "", "error_msg": "",
                 "text_head": "", "finish": ""}
    started = time.time()
    try:
        with urllib.request.urlopen(req, timeout=TIMEOUT) as resp:
            text = resp.read().decode("utf-8", "replace")
            rec["status"] = resp.status
    except urllib.error.HTTPError as e:
        text = e.read().decode("utf-8", "replace") if e.fp else ""
        rec["status"] = e.code
    except Exception as e:  # noqa: BLE001
        rec["status"] = 0
        rec["error_msg"] = "%s: %s" % (type(e).__name__, e)
        rec["elapsed_ms"] = int((time.time() - started) * 1000)
        return rec
    rec["elapsed_ms"] = int((time.time() - started) * 1000)
    rec["body_head"] = text[:600]
    try:
        data = json.loads(text)
    except Exception:  # noqa: BLE001
        return rec
    err = data.get("error")
    if isinstance(err, dict):
        rec["error_code"] = str(err.get("code") or err.get("type") or "")
        rec["error_msg"] = str(err.get("message") or "")[:300]
    elif err:
        rec["error_msg"] = str(err)[:300]
    if data.get("base_resp"):
        br = data["base_resp"] or {}
        rec["error_code"] = rec["error_code"] or str(br.get("status_code") or "")
        rec["error_msg"] = rec["error_msg"] or str(br.get("status_msg") or "")[:300]
    choices = data.get("choices") or []
    if choices:
        msg = (choices[0] or {}).get("message") or {}
        rec["text_head"] = str(msg.get("content") or "")[:160]
        rec["finish"] = str((choices[0] or {}).get("finish_reason") or "")
    return rec


# ------------------------------------------------------------------ 判定
def judge(case: dict, rec: dict) -> tuple[str, str]:
    status = rec["status"]
    blob = (rec.get("error_msg", "") + " " + rec.get("body_head", "")).lower()
    toolish = any(k in blob for k in ("tool_call_id", "tool_calls", "tool_call", "tool"))

    if case["expect"] == 200:
        if status == 200:
            return "ok", "合法请求正常放行"
        if status == 404:
            return "precond_fail", "控制组 404：接入地址/方法错误，结论不成立"
        if status == 401 or status == 403:
            return "precond_fail", "控制组 %d：鉴权/分组问题，结论不成立" % status
        if status == 400 and not toolish:
            return "precond_fail", "控制组即被拒，多半是模型名/路由/分组问题，负向结论不成立"
        return "precond_fail", "控制组未返回 200（%s）" % status

    if status == 200:
        return "defect", "非法请求被放行（200）"
    if status == 400 and toolish:
        return "ok", "已按规范拒绝（400 且报文指向 tool）"
    if status == 400:
        return "suspect", "400 但报文与 tool 无关，不能算通过"
    return "suspect", "非预期状态码 %s" % status


def run_channel(chan: int | None, model: str, url: str, btok: str, plan_name: str = "default") -> dict:
    key = pinned(btok, chan)
    plan = build_plan(model, plan_name)
    out = {"channel": chan, "model": model, "url": url, "cases": []}
    for case in plan:
        rec = post(url + EP, case["payload"], key)
        verdict, note = judge(case, rec)
        out["cases"].append({
            "id": case["id"], "grp": case["grp"], "desc": case["desc"],
            "expect": case["expect"], "status": rec["status"],
            "verdict": verdict, "note": note, "elapsed_ms": rec["elapsed_ms"],
            "error_code": rec["error_code"], "error_msg": rec["error_msg"],
            "finish": rec["finish"], "text_head": rec["text_head"],
            "body_head": rec["body_head"],
        })
    neg = [c for c in out["cases"] if c["expect"] != 200]
    out["defects"] = [c["id"] for c in neg if c["verdict"] == "defect"]
    out["suspects"] = [c["id"] for c in neg if c["verdict"] == "suspect"]
    out["precond_ok"] = all(c["verdict"] != "precond_fail"
                            for c in out["cases"] if c["expect"] == 200)
    out["verdict"] = ("无缺陷" if not out["defects"] and not out["suspects"] and out["precond_ok"]
                      else ("放行缺陷" if out["defects"] else "存疑/前置失败"))
    return out


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--channels", default="", help="540,527,511；留空走默认路由")
    ap.add_argument("--model", default=MODEL_DEFAULT)
    ap.add_argument("--url", default=None)
    ap.add_argument("--concurrency", type=int, default=3)
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--plan", default="default", choices=["default", "vendor"],
                    help="default=自建 3 例；vendor=厂商功能测试表原样 2 例")
    ap.add_argument("--out", default=None)
    args = ap.parse_args()

    url = gateway(args.url)
    targets: list[tuple[int | None, str]] = []
    if args.channels.strip():
        for part in args.channels.split(","):
            part = part.strip()
            if not part:
                continue
            if ":" in part:
                cid_s, mdl = part.split(":", 1)
                targets.append((int(cid_s), mdl.strip()))
            else:
                targets.append((int(part), args.model))
    else:
        targets.append((None, args.model))

    if args.dry_run:
        print("gateway=%s  endpoint=%s" % (url, EP))
        for cid, mdl in targets:
            print("  channel %-6s model=%s" % (cid or "default", mdl))
            for case in build_plan(mdl, args.plan):
                print("    [%s] %-9s expect=%d  %s" % (case["grp"], case["id"], case["expect"], case["desc"]))
        return 0

    btok = base_token()
    results = []
    if args.concurrency > 1 and len(targets) > 1:
        import concurrent.futures as cf

        with cf.ThreadPoolExecutor(max_workers=args.concurrency) as ex:
            futs = {ex.submit(run_channel, cid, mdl, url, btok, args.plan): cid for cid, mdl in targets}
            for fut in cf.as_completed(futs):
                cid = futs[fut]
                try:
                    results.append(fut.result())
                except Exception as e:  # noqa: BLE001
                    results.append({"channel": cid, "cases": [], "verdict": "执行异常",
                                    "error": "%s: %s" % (type(e).__name__, e)})
    else:
        for cid, mdl in targets:
            results.append(run_channel(cid, mdl, url, btok, args.plan))

    order = {c: i for i, (c, _) in enumerate(targets)}
    results.sort(key=lambda r: order.get(r.get("channel"), 999))

    for res in results:
        print("\n=== 渠道 %s  model=%s  → %s" % (res.get("channel"), res.get("model"), res.get("verdict")))
        if res.get("error"):
            print("  执行异常：%s" % res["error"])
            continue
        print("  %-9s %-7s %-6s %-8s %-8s %s" % ("用例", "组", "状态码", "判定", "耗时ms", "说明"))
        for c in res["cases"]:
            print("  %-9s %-7s %-6s %-8s %-8s %s" % (
                c["id"], c["grp"], c["status"], c["verdict"], c["elapsed_ms"], c["note"]))
            if c["error_msg"]:
                print("        报文：code=%s msg=%s" % (c["error_code"] or "-", c["error_msg"][:200]))
            elif c["text_head"]:
                print("        正文：%s" % c["text_head"][:120])

    out = args.out or os.path.join(
        os.path.dirname(HERE), "reports",
        "_tool_call_id_guard_%s%s.json" % ("_".join(str(r.get("channel")) for r in results),
                                          "" if args.plan == "default" else "_" + args.plan))
    os.makedirs(os.path.dirname(out), exist_ok=True)
    with open(out, "w", encoding="utf-8") as fh:
        json.dump({"gateway": url, "endpoint": EP, "results": results,
                   "generated_at": time.strftime("%Y-%m-%d %H:%M:%S")},
                  fh, ensure_ascii=False, indent=2)
    print("\nJSON: %s" % out)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
