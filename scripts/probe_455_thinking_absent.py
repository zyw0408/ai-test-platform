#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""渠道 455 / kimi-k3.1-pro：排查「思考 token 消失」的触发条件（仅 OpenAI chat 协议）。

用法:
    python scripts/probe_455_thinking_absent.py --cond base_algo
    python scripts/probe_455_thinking_absent.py --cond simple_math_s --mode s
    python scripts/probe_455_thinking_absent.py --list
    python scripts/probe_455_thinking_absent.py --cond ALL      # 全跑（自行控制）

产出:
    _tasks/455_thinking_absent_evidence/results.json   （逐 cond 追加/覆盖）
    _tasks/455_thinking_absent_evidence/raw/<cond>_<mode>.txt （原始报文）
"""
import argparse
import json
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))
import site_creds  # noqa: E402

GATEWAY = "https://pinducloud.com.cn/v1/chat/completions"
MODEL = "kimi-k3.1-pro"
OUT = ROOT / "_tasks" / "455_thinking_absent_evidence"
RAW = OUT / "raw"

ALGO = ("给定数组 nums=[3,34,4,12,5,2] 与目标 target=9，用 0/1 背包子集和"
        "判断是否存在子集和等于 9，请在推理里写出 dp 状态转移的关键步骤后再给结论。")
SIMPLE = "1+1 等于几？"
GREET = "你好"
EXPLAIN = "用一句话说明什么是 HTTP 协议。"

LONG_SYS = ("你是一个严谨的算法助教。请始终使用中文回答；回答前先在心里完整推演算法步骤，"
            "确保状态定义、初始化、转移方程、遍历顺序与边界条件都正确；"
            "如果存在多种解法，优先给出空间复杂度更优的那一种；"
            "不要输出与问题无关的寒暄。") * 12

TOOLS = [{
    "type": "function",
    "function": {
        "name": "get_weather",
        "description": "查询指定城市的当前天气",
        "parameters": {
            "type": "object",
            "properties": {"city": {"type": "string", "description": "城市名"}},
            "required": ["city"],
        },
    },
}]

TOOLS_CODE = [{
    "type": "function",
    "function": {
        "name": "code_exec",
        "description": "在沙箱里执行一段 shell 命令并返回 stdout",
        "parameters": {
            "type": "object",
            "properties": {"cmd": {"type": "string", "description": "要执行的命令"}},
            "required": ["cmd"],
        },
    },
}]

Q_WEATHER = "北京今天天气怎么样？"
Q_LIST = "列出当前工作目录下的文件，用 shell 命令查看。"

HIGH = {"reasoning_effort": "high"}


def _msgs(*pairs):
    return [{"role": r, "content": c} for r, c in pairs]


CONDS = {
    # ---- 基线 ----
    "base_algo": dict(desc="算法题 + effort=high（基线，应有思考）", mode="ns",
                      messages=_msgs(("user", ALGO)), extra=dict(HIGH)),
    "base_algo_s": dict(desc="算法题 + effort=high 流式（基线）", mode="s",
                        messages=_msgs(("user", ALGO)), extra=dict(HIGH)),
    # ---- 显式关闭 ----
    "think_disabled": dict(desc="thinking:{type:disabled}", mode="ns",
                           messages=_msgs(("user", ALGO)),
                           extra={"reasoning_effort": "high", "thinking": {"type": "disabled"}}),
    "enable_thinking_false": dict(desc="enable_thinking:false", mode="ns",
                                  messages=_msgs(("user", ALGO)),
                                  extra={"reasoning_effort": "high", "enable_thinking": False}),
    # ---- effort 档位 ----
    "effort_none": dict(desc="reasoning_effort=none", mode="ns",
                        messages=_msgs(("user", ALGO)), extra={"reasoning_effort": "none"}),
    "effort_minimal": dict(desc="reasoning_effort=minimal", mode="ns",
                           messages=_msgs(("user", ALGO)), extra={"reasoning_effort": "minimal"}),
    # ---- 题目难度 ----
    "simple_math": dict(desc="1+1（极简题）+ effort=high", mode="ns",
                        messages=_msgs(("user", SIMPLE)), extra=dict(HIGH)),
    "simple_math_s": dict(desc="1+1 + effort=high 流式", mode="s",
                          messages=_msgs(("user", SIMPLE)), extra=dict(HIGH)),
    "greeting": dict(desc="你好（寒暄）+ effort=high", mode="ns",
                     messages=_msgs(("user", GREET)), extra=dict(HIGH)),
    "explain": dict(desc="一句话说明 HTTP + effort=high", mode="ns",
                    messages=_msgs(("user", EXPLAIN)), extra=dict(HIGH)),
    # ---- 预算极值 ----
    "mt1": dict(desc="算法题 max_tokens=1", mode="ns",
                messages=_msgs(("user", ALGO)), extra={"reasoning_effort": "high", "max_tokens": 1}),
    "mt4": dict(desc="算法题 max_tokens=4", mode="ns",
                messages=_msgs(("user", ALGO)), extra={"reasoning_effort": "high", "max_tokens": 4}),
    "mt8": dict(desc="算法题 max_tokens=8", mode="ns",
                messages=_msgs(("user", ALGO)), extra={"reasoning_effort": "high", "max_tokens": 8}),
    "no_mt": dict(desc="算法题 不传 max_tokens", mode="ns",
                  messages=_msgs(("user", ALGO)), extra=dict(HIGH), omit_max_tokens=True),
    "mt_large": dict(desc="算法题 max_tokens=8192", mode="ns",
                     messages=_msgs(("user", ALGO)), extra={"reasoning_effort": "high", "max_tokens": 8192}),
    # ---- 采样参数 / 输出格式 ----
    "temp0_simple": dict(desc="1+1 + temperature=0 + effort=high", mode="ns",
                         messages=_msgs(("user", SIMPLE)),
                         extra={"reasoning_effort": "high", "temperature": 0}),
    "json_mode": dict(desc="1+1 + response_format=json_object", mode="ns",
                      messages=_msgs(("user", SIMPLE)),
                      extra={"reasoning_effort": "high",
                             "response_format": {"type": "json_object"}}),
    # ---- 工具调用 ----
    "tools_auto": dict(desc="HTTP 题 + tools + tool_choice=auto", mode="ns",
                       messages=_msgs(("user", EXPLAIN)),
                       extra={"reasoning_effort": "high", "tools": TOOLS, "tool_choice": "auto"}),
    "tools_forced": dict(desc="HTTP 题 + tools + tool_choice=强制函数", mode="ns",
                         messages=_msgs(("user", EXPLAIN)),
                         extra={"reasoning_effort": "high", "tools": TOOLS,
                                "tool_choice": {"type": "function",
                                                "function": {"name": "get_weather"}}}),
    # ---- 停止符 / 提示词压制 ----
    "stop_nl": dict(desc="算法题 + stop=[换行]", mode="ns",
                    messages=_msgs(("user", ALGO)),
                    extra={"reasoning_effort": "high", "stop": ["\n"]}),
    "sys_no_think": dict(desc="system 明令『不要思考』+ 算法题", mode="ns",
                         messages=_msgs(("system", "直接给出最终答案，不要做任何思考过程。"),
                                        ("user", ALGO)), extra=dict(HIGH)),
    "sys_terse": dict(desc="system 要求极简输出 + 算法题", mode="ns",
                      messages=_msgs(("system", "只输出一个数字或一句话结论，不要解释。"),
                                     ("user", ALGO)), extra=dict(HIGH)),
    # ---- 多轮 / 长上下文 ----
    "multiturn": dict(desc="多轮（简答→简答）+ effort=high", mode="ns",
                      messages=_msgs(("user", SIMPLE), ("assistant", "2"),
                                     ("user", "那 2+2 呢？")), extra=dict(HIGH)),
    "long_sys": dict(desc="长 system 提示（~1.5k 字）+ 算法题", mode="ns",
                     messages=_msgs(("system", LONG_SYS), ("user", ALGO)), extra=dict(HIGH)),
    # ---- 真实触发工具调用（对齐截图形态：content + tool_calls）----
    "tc_weather_auto": dict(desc="天气题 + tools + tool_choice=auto（应真发起调用）", mode="ns",
                            messages=_msgs(("user", Q_WEATHER)),
                            extra={"reasoning_effort": "high", "tools": TOOLS, "tool_choice": "auto"}),
    "tc_weather_auto_s": dict(desc="天气题 + tools + auto 流式", mode="s",
                              messages=_msgs(("user", Q_WEATHER)),
                              extra={"reasoning_effort": "high", "tools": TOOLS, "tool_choice": "auto"}),
    "tc_codeexec_auto": dict(desc="列目录 + code_exec 工具 + auto（复刻截图形状）", mode="ns",
                             messages=_msgs(("user", Q_LIST)),
                             extra={"reasoning_effort": "high", "tools": TOOLS_CODE,
                                    "tool_choice": "auto"}),
    "tc_codeexec_auto_s": dict(desc="列目录 + code_exec + auto 流式", mode="s",
                               messages=_msgs(("user", Q_LIST)),
                               extra={"reasoning_effort": "high", "tools": TOOLS_CODE,
                                      "tool_choice": "auto"}),
    "tc_weather_required": dict(desc="天气题 + tool_choice=required", mode="ns",
                                messages=_msgs(("user", Q_WEATHER)),
                                extra={"reasoning_effort": "high", "tools": TOOLS,
                                       "tool_choice": "required"}),
    "tc_think_off_with_tools": dict(desc="天气题 + tools + auto 且 thinking 关闭（截图猜测组合）", mode="ns",
                                    messages=_msgs(("user", Q_WEATHER)),
                                    extra={"reasoning_effort": "high", "tools": TOOLS,
                                           "tool_choice": "auto", "thinking": {"type": "disabled"}}),
    "tc_after_tool_result": dict(desc="工具结果回传后续问（看思考是否恢复）", mode="ns",
                                 messages=_msgs(("user", Q_WEATHER)),
                                 extra={"reasoning_effort": "high", "tools": TOOLS,
                                        "tool_choice": "auto"},
                                 followup="北京今天天气 26 度多云。请据此给出穿衣建议。"),
    "tc_disabled_forced": dict(desc="thinking 关闭 + tool_choice=强制函数（截图最可能的组合）", mode="ns",
                               messages=_msgs(("user", Q_LIST)),
                               extra={"thinking": {"type": "disabled"}, "tools": TOOLS_CODE,
                                      "tool_choice": {"type": "function",
                                                      "function": {"name": "code_exec"}}}),
    "tc_disabled_required": dict(desc="thinking 关闭 + tool_choice=required", mode="ns",
                                 messages=_msgs(("user", Q_WEATHER)),
                                 extra={"thinking": {"type": "disabled"}, "tools": TOOLS,
                                        "tool_choice": "required"}),
    "tc_effort_none_tools": dict(desc="effort=none + tools + auto", mode="ns",
                                 messages=_msgs(("user", Q_WEATHER)),
                                 extra={"reasoning_effort": "none", "tools": TOOLS,
                                        "tool_choice": "auto"}),
    "tc_agent_preamble": dict(desc="agent 风格（先说一句要干什么再调 code_exec）+ effort=high", mode="ns",
                              messages=_msgs(("system", "你是编码助手，动手前先用一句话说明你将要做什么。"),
                                             ("user", "看看当前仓库结构。")),
                              extra={"reasoning_effort": "high", "tools": TOOLS_CODE,
                                     "tool_choice": "auto"}),
    # ---- JSON 模式专项（response_format 是否抑制思考）----
    "js_algo_ns": dict(desc="算法题 + response_format=json_object + effort=high", mode="ns",
                       messages=_msgs(("user", ALGO)),
                       extra={"reasoning_effort": "high",
                              "response_format": {"type": "json_object"}}),
    "js_algo_s": dict(desc="算法题 + json_object 流式", mode="s",
                      messages=_msgs(("user", ALGO)),
                      extra={"reasoning_effort": "high",
                             "response_format": {"type": "json_object"}}),
    "js_algo_plain": dict(desc="算法题 无 response_format（同批次基线）", mode="ns",
                          messages=_msgs(("user", ALGO)), extra=dict(HIGH)),
    "js_algo_think_enabled": dict(desc="算法题 + json_object + thinking:{type:enabled}", mode="ns",
                                  messages=_msgs(("user", ALGO)),
                                  extra={"reasoning_effort": "high",
                                         "thinking": {"type": "enabled"},
                                         "response_format": {"type": "json_object"}}),
    "js_algo_minimal": dict(desc="算法题 + json_object + effort=minimal", mode="ns",
                            messages=_msgs(("user", ALGO)),
                            extra={"reasoning_effort": "minimal",
                                   "response_format": {"type": "json_object"}}),
    "js_algo_no_effort": dict(desc="算法题 + json_object 不传 effort", mode="ns",
                              messages=_msgs(("user", ALGO)),
                              extra={"response_format": {"type": "json_object"}}),
    "js_sys_only": dict(desc="算法题 + system 要求只输出 JSON（不带 response_format）", mode="ns",
                        messages=_msgs(("system", "只输出一个 JSON 对象，不要任何 JSON 之外的文字。"),
                                       ("user", ALGO)), extra=dict(HIGH)),
    "js_user_only": dict(desc="算法题 + 用户句里要求 JSON（不带 response_format）", mode="ns",
                         messages=_msgs(("user", ALGO + " 请用 JSON 格式输出结论。")),
                         extra=dict(HIGH)),
    "js_schema_algo": dict(desc="算法题 + response_format=json_schema（严格 schema）", mode="ns",
                           messages=_msgs(("user", ALGO)),
                           extra={"reasoning_effort": "high",
                                  "response_format": {"type": "json_schema", "json_schema": {
                                      "name": "dp_answer", "strict": True,
                                      "schema": {"type": "object",
                                                 "properties": {"feasible": {"type": "boolean"},
                                                                "answer": {"type": "string"}},
                                                 "required": ["feasible", "answer"],
                                                 "additionalProperties": False}}}}),
    "js_explain": dict(desc="一句话说明 HTTP + json_object（中等题）", mode="ns",
                       messages=_msgs(("user", EXPLAIN)),
                       extra={"reasoning_effort": "high",
                              "response_format": {"type": "json_object"}}),
    "js_tools": dict(desc="天气题 + json_object + tools + auto（组合）", mode="ns",
                     messages=_msgs(("user", Q_WEATHER)),
                     extra={"reasoning_effort": "high", "tools": TOOLS, "tool_choice": "auto",
                            "response_format": {"type": "json_object"}}),
    "js_algo_mt4096": dict(desc="算法题 + json_object + max_tokens=4096", mode="ns",
                           messages=_msgs(("user", ALGO)),
                           extra={"reasoning_effort": "high", "max_tokens": 4096,
                                  "response_format": {"type": "json_object"}}),
    # ---- 键序 + 「思考开着时工具调用会不会丢 reasoning」专项 ----
    "kx_codeexec_auto_on": dict(desc="code_exec + auto + thinking enabled", mode="ns",
                                messages=_msgs(("user", Q_LIST)),
                                extra={"reasoning_effort": "high", "tools": TOOLS_CODE,
                                       "tool_choice": "auto", "thinking": {"type": "enabled"}}),
    "kx_codeexec_required_on": dict(desc="code_exec + required + thinking enabled", mode="ns",
                                    messages=_msgs(("user", Q_LIST)),
                                    extra={"reasoning_effort": "high", "tools": TOOLS_CODE,
                                           "tool_choice": "required", "thinking": {"type": "enabled"}}),
    "kx_codeexec_specified_on": dict(desc="code_exec + 指定函数 + thinking enabled（预期 400）", mode="ns",
                                     messages=_msgs(("user", Q_LIST)),
                                     extra={"reasoning_effort": "high", "tools": TOOLS_CODE,
                                            "tool_choice": {"type": "function",
                                                            "function": {"name": "code_exec"}},
                                            "thinking": {"type": "enabled"}}),
    "kx_codeexec_specified_off": dict(desc="code_exec + 指定函数 + thinking disabled（应得截图形态）", mode="ns",
                                      messages=_msgs(("user", Q_LIST)),
                                      extra={"tools": TOOLS_CODE, "thinking": {"type": "disabled"},
                                             "tool_choice": {"type": "function",
                                                             "function": {"name": "code_exec"}}}),
    "kx_codeexec_required_off": dict(desc="code_exec + required + thinking disabled", mode="ns",
                                     messages=_msgs(("user", Q_LIST)),
                                     extra={"tools": TOOLS_CODE, "thinking": {"type": "disabled"},
                                            "tool_choice": "required"}),
    "kx_parallel_false": dict(desc="code_exec + auto + parallel_tool_calls=false + thinking enabled", mode="ns",
                              messages=_msgs(("user", Q_LIST)),
                              extra={"reasoning_effort": "high", "tools": TOOLS_CODE,
                                     "tool_choice": "auto", "parallel_tool_calls": False,
                                     "thinking": {"type": "enabled"}}),
    "kx_long_system_auto": dict(desc="长 system 要求先解释再动手 + auto + thinking enabled", mode="ns",
                                messages=_msgs(("system", LONG_SYS + "\n动手前必须先用一句话说明你要做什么。"),
                                               ("user", "看看当前仓库的目录结构。")),
                                extra={"reasoning_effort": "high", "tools": TOOLS_CODE,
                                       "tool_choice": "auto", "thinking": {"type": "enabled"}}),
    "kx_two_calls_auto": dict(desc="要求连跑两条命令 + auto + thinking enabled", mode="ns",
                              messages=_msgs(("user", "先查看当前目录结构，再查看 git 状态。")),
                              extra={"reasoning_effort": "high", "tools": TOOLS_CODE,
                                     "tool_choice": "auto", "thinking": {"type": "enabled"}}),
    "kx_auto_stream_on": dict(desc="code_exec + auto + thinking enabled 流式", mode="s",
                              messages=_msgs(("user", Q_LIST)),
                              extra={"reasoning_effort": "high", "tools": TOOLS_CODE,
                                     "tool_choice": "auto", "thinking": {"type": "enabled"}}),
    "kx_effort_medium_auto": dict(desc="code_exec + auto + effort=medium", mode="ns",
                                  messages=_msgs(("user", Q_LIST)),
                                  extra={"reasoning_effort": "medium", "tools": TOOLS_CODE,
                                         "tool_choice": "auto"}),
}


def _parse_sse(raw):
    think, text, chunks, think_chunks = [], [], 0, 0
    finish, usage, first_think, first_text = None, None, None, None
    tool_names = []
    t0 = time.time()
    for blk in raw.replace("\r\n", "\n").split("\n\n"):
        for line in blk.split("\n"):
            if not line.startswith("data:"):
                continue
            p = line[5:].strip()
            if not p or p == "[DONE]":
                continue
            try:
                o = json.loads(p)
            except Exception:
                continue
            if o.get("error"):
                return think, text, chunks, think_chunks, "error", usage, first_think, first_text, tool_names
            if o.get("usage"):
                usage = o["usage"]
            ch = (o.get("choices") or [{}])[0]
            d = ch.get("delta") or {}
            rc = d.get("reasoning_content")
            if rc:
                if first_think is None:
                    first_think = round(time.time() - t0, 3)
                think.append(rc)
                think_chunks += 1
            if d.get("content"):
                if first_text is None:
                    first_text = round(time.time() - t0, 3)
                text.append(d["content"])
            for tc in (d.get("tool_calls") or []):
                nm = ((tc.get("function") or {}).get("name"))
                if nm and nm not in tool_names:
                    tool_names.append(nm)
            if ch.get("finish_reason"):
                finish = ch["finish_reason"]
            chunks += 1
    return think, text, chunks, think_chunks, finish, usage, first_think, first_text, tool_names


def _send(body, tag):
    key = site_creds.resolve("cn", "token") + "-455"
    req = urllib.request.Request(
        GATEWAY, data=json.dumps(body, ensure_ascii=False).encode("utf-8"),
        headers={"Authorization": "Bearer " + key, "Content-Type": "application/json"},
        method="POST")
    t0 = time.time()
    try:
        raw = urllib.request.urlopen(req, timeout=600).read().decode("utf-8", "replace")
        code = 200
    except urllib.error.HTTPError as e:
        raw = e.read().decode("utf-8", "replace")
        code = e.code
    except Exception as e:  # noqa: BLE001
        raw = "EXC: %r" % (e,)
        code = -1
    RAW.mkdir(parents=True, exist_ok=True)
    (RAW / ("%s.txt" % tag)).write_text(
        "PAYLOAD\n%s\n\nRESPONSE\n%s" % (json.dumps(body, ensure_ascii=False, indent=1), raw),
        encoding="utf-8")
    return raw, code, round(time.time() - t0, 2)


def run_one(cond, mode=None):
    c = CONDS[cond]
    mode = mode or c.get("mode", "ns")
    body = {"model": MODEL, "messages": c["messages"], "stream": mode == "s"}
    if not c.get("omit_max_tokens"):
        body["max_tokens"] = 1024
    body.update(c.get("extra") or {})

    raw, code, elapsed = _send(body, "%s_%s" % (cond, mode))
    rec = {"cond": cond, "mode": mode, "desc": c["desc"],
           "payload_keys": sorted(body.keys()), "http": code, "elapsed": elapsed}

    # 多轮：把首轮的 tool_calls 与工具结果回传，观察第二轮思考是否恢复
    if c.get("followup") and code == 200 and mode == "ns":
        try:
            o1 = json.loads(raw)
            m1 = (o1.get("choices") or [{}])[0].get("message") or {}
            tcs = m1.get("tool_calls") or []
            rec["phase1"] = {"tool_calls": len(tcs),
                             "thinking_chars": len(m1.get("reasoning_content") or ""),
                             "text_chars": len(m1.get("content") or "")}
            if tcs:
                msgs2 = list(c["messages"]) + [{
                    "role": "assistant",
                    "content": m1.get("content") or "",
                    "tool_calls": tcs,
                }, {
                    "role": "tool",
                    "tool_call_id": tcs[0].get("id"),
                    "content": "{\"ok\": true, \"detail\": \"北京 26 度，多云\"}",
                }, {"role": "user", "content": c["followup"]}]
                body2 = dict(body)
                body2["messages"] = msgs2
                body2["stream"] = False
                raw, code, elapsed = _send(body2, "%s_%s_p2" % (cond, mode))
                rec.update(http=code, elapsed=elapsed, is_followup=True,
                           payload_keys=sorted(body2.keys()))
        except Exception as e:  # noqa: BLE001
            rec["phase1_error"] = repr(e)

    if mode == "ns":
        try:
            o = json.loads(raw)
        except Exception:
            o = None
        if not o:
            rec.update(parse_error=True, body_head=raw[:400])
        else:
            ch = (o.get("choices") or [{}])[0]
            m = ch.get("message") or {}
            u = o.get("usage") or {}
            det = (u.get("completion_tokens_details") or {})
            th = m.get("reasoning_content")
            rec.update({
                "message_keys": sorted(m.keys()),
                "message_keys_raw": list(m.keys()),
                "reasoning_key_present": "reasoning_content" in m,
                "thinking_chars": len(th or ""),
                "text_chars": len(m.get("content") or ""),
                "finish": ch.get("finish_reason"),
                "prompt_tokens": u.get("prompt_tokens"),
                "completion_tokens": u.get("completion_tokens"),
                "reasoning_tokens": det.get("reasoning_tokens"),
                "has_details": "completion_tokens_details" in u,
                "tool_calls": len(m.get("tool_calls") or []),
                "tool_names": [((t.get("function") or {}).get("name")) for t in (m.get("tool_calls") or [])],
                "thinking_tail": (th or "")[-90:],
                "text_head": (m.get("content") or "")[:90],
            })
    else:
        (think, text, chunks, tch, finish, usage, ft, fx,
         tool_names) = _parse_sse(raw)
        det = ((usage or {}).get("completion_tokens_details") or {})
        rec.update({
            "chunks": chunks,
            "thinking_chunks": tch,
            "thinking_chars": sum(len(x) for x in think),
            "text_chars": sum(len(x) for x in text),
            "finish": finish,
            "prompt_tokens": (usage or {}).get("prompt_tokens"),
            "completion_tokens": (usage or {}).get("completion_tokens"),
            "reasoning_tokens": det.get("reasoning_tokens"),
            "usage_seen": usage is not None,
            "first_think_at": ft, "first_text_at": fx,
            "tool_names": tool_names,
            "thinking_tail": "".join(think)[-90:],
            "text_head": "".join(text)[:90],
        })

    OUT.mkdir(parents=True, exist_ok=True)
    path = OUT / "results.json"
    rows = []
    if path.exists():
        try:
            rows = json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            rows = []
    rows = [r for r in rows if not (r.get("cond") == cond and r.get("mode") == mode)]
    rows.append(rec)
    path.write_text(json.dumps(rows, ensure_ascii=False, indent=1), encoding="utf-8")
    return rec


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--cond", required=False, help="条件名，或 ALL")
    ap.add_argument("--mode", choices=["ns", "s"], default=None)
    ap.add_argument("--list", action="store_true")
    a = ap.parse_args()

    if a.list:
        for k, v in CONDS.items():
            print("%-22s %s" % (k, v["desc"]))
        return 0

    names = list(CONDS) if a.cond == "ALL" else [a.cond]
    bad = 0
    for n in names:
        if n not in CONDS:
            print("UNKNOWN cond: %s" % n)
            return 2
        r = run_one(n, a.mode)
        print("%-22s %-3s http=%-4s think=%-5s text=%-5s rt=%-5s finish=%-8s %s" % (
            r["cond"], r["mode"], r["http"], r.get("thinking_chars"), r.get("text_chars"),
            r.get("reasoning_tokens"), r.get("finish"),
            "" if r["http"] == 200 else str(r.get("body_head", ""))[:120]))
        if r["http"] != 200:
            bad += 1
    return 0 if names and bad < len(names) else 0


if __name__ == "__main__":
    sys.exit(main())
