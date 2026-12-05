"""354(Moonshot 官方直连) vs 455(smartlai) 思维链问题对照。

覆盖已发现的"问题轴"：thinking 开关、response_format 抑制、max_tokens 共享预算、
tool_choice 与思考互斥、temperature 限制、messages/responses 的 signature 与分片粒度。

用法：
  python scripts/probe_354_vs_455_thinking.py --channel 354 --out _tasks/ch354_thinking/results.json
"""
import argparse
import json
import re
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
import site_creds  # noqa: E402

BASE = "https://pinducloud.com.cn"
MODEL = "kimi-k3.1-pro"

ALGO = "nums=[3,34,4,12,5,2]，判断是否存在子集和等于 9，给出一个子集。"
THINK_ASK = "先仔细思考，再回答：" + ALGO
SIMPLE = "9.11 和 9.9 哪个大？只回答结论。"

TOOLS = [{
    "type": "function",
    "function": {
        "name": "code_exec",
        "description": "执行 shell 命令",
        "parameters": {"type": "object", "properties": {"cmd": {"type": "string"}}, "required": ["cmd"]},
    },
}]

TH_ON = {"type": "enabled"}
JSON_OBJ = {"type": "json_object"}


def chat_payload(**kw):
    p = {"model": MODEL, "messages": [{"role": "user", "content": ALGO}], "max_tokens": 1024, "stream": False}
    p.update(kw)
    return p


# (case, protocol, stream, payload, note)
CASES = [
    ("c_plain", "chat", False, chat_payload(thinking=TH_ON), "thinking 开启基线"),
    ("c_plain_s", "chat", True, chat_payload(thinking=TH_ON, stream=True), "thinking 流式分片粒度"),
    ("c_th_off", "chat", False, chat_payload(thinking={"type": "disabled"}), "thinking 关闭"),
    ("c_effort_none", "chat", False, chat_payload(reasoning_effort="none"), "effort=none"),
    ("c_enable_thinking", "chat", False, chat_payload(enable_thinking=True), "enable_thinking=true 是否等效"),
    ("c_json_obj", "chat", False, chat_payload(thinking=TH_ON, response_format={"type": "json_object"}), "response_format=json_object 是否关思考"),
    ("c_json_sch", "chat", False, chat_payload(thinking=TH_ON, response_format={"type": "json_schema", "json_schema": {"name": "r", "strict": True, "schema": {"type": "object", "properties": {"feasible": {"type": "boolean"}, "answer": {"type": "string"}}, "required": ["feasible", "answer"], "additionalProperties": False}}}), "json_schema 是否关思考"),
    ("c_sys_json", "chat", False, chat_payload(model=MODEL, messages=[{"role": "system", "content": "只输出 JSON。"}, {"role": "user", "content": ALGO}], thinking=TH_ON), "仅 system 要求 JSON（对照）"),
    ("c_mt16", "chat", False, chat_payload(thinking=TH_ON, reasoning_effort="high", max_tokens=16), "max_tokens=16 撞顶"),
    ("c_mt256", "chat", False, chat_payload(thinking=TH_ON, reasoning_effort="high", max_tokens=256), "max_tokens=256"),
    ("c_mt1024", "chat", False, chat_payload(thinking=TH_ON, reasoning_effort="high", max_tokens=1024), "max_tokens=1024"),
    ("c_thoff_thinkprompt", "chat", False, chat_payload(thinking={"type": "disabled"}, messages=[{"role": "user", "content": THINK_ASK}]), "关思考但要求先想"),
    ("c_temp0", "chat", False, chat_payload(thinking=TH_ON, temperature=0, messages=[{"role": "user", "content": SIMPLE}]), "temperature=0"),
    ("c_tc_specified", "chat", False, chat_payload(thinking=TH_ON, tools=TOOLS, tool_choice={"type": "function", "function": {"name": "code_exec"}}), "tool_choice=指定函数 + 思考"),
    ("c_tc_required", "chat", False, chat_payload(thinking=TH_ON, tools=TOOLS, tool_choice="required"), "tool_choice=required + 思考"),
    ("m_plain_ns", "messages", False, {"model": MODEL, "max_tokens": 1024, "thinking": {"type": "enabled", "budget_tokens": 2048},
                                       "messages": [{"role": "user", "content": ALGO}]}, "messages 非流式 thinking 块/signature"),
    ("m_plain_s", "messages", True, {"model": MODEL, "max_tokens": 1024, "stream": True, "thinking": {"type": "enabled", "budget_tokens": 2048},
                                     "messages": [{"role": "user", "content": ALGO}]}, "messages 流式 thinking_delta/signature_delta"),
    ("r_plain_ns", "responses", False, {"model": MODEL, "input": ALGO, "max_output_tokens": 1024, "reasoning": {"effort": "high"}}, "responses 非流式 reasoning summary"),
    ("r_plain_s", "responses", True, {"model": MODEL, "input": ALGO, "max_output_tokens": 1024, "stream": True, "reasoning": {"effort": "high"}}, "responses 流式 summary 分片"),
]

PATHS = {"chat": "/v1/chat/completions", "messages": "/v1/messages", "responses": "/v1/responses"}
MARK = re.compile(r"<thought>|thinking:|\[思考\]|【思考】|先想清楚|内部思考|思考：|思路：")


def post(path, key, payload, timeout=300):
    req = urllib.request.Request(
        BASE + path,
        data=json.dumps(payload).encode(),
        headers={"Content-Type": "application/json", "Authorization": f"Bearer {key}"},
        method="POST",
    )
    t0 = time.time()
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, r.read().decode("utf-8", "replace"), time.time() - t0, dict(r.headers)
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode("utf-8", "replace"), time.time() - t0, dict(e.headers)


def parse_sse(body):
    """返回 [(event_type, data_dict)]，忽略 [DONE] 与非 JSON 行。"""
    out = []
    for line in body.splitlines():
        line = line.strip()
        if not line or line.startswith(":"):
            continue
        if line.startswith("event:"):
            ev = line[6:].strip()
            out.append(("__event__", {"event": ev}))
            continue
        if not line.startswith("data:"):
            continue
        raw = line[5:].strip()
        if raw == "[DONE]":
            out.append(("__done__", {}))
            continue
        try:
            j = json.loads(raw)
        except Exception:  # noqa: BLE001
            continue
        et = j.get("type") or j.get("object") or "data"
        out.append((et, j))
    return out


def analyze(case, proto, stream, status, body, dt):
    r = {"case": case, "protocol": proto, "stream": stream, "http": status, "rt_s": round(dt, 2)}
    if status != 200:
        r["error"] = re.sub(r"\s+", " ", body)[:300]
        return r

    if proto == "chat":
        if not stream:
            j = json.loads(body)
            m = j["choices"][0]["message"]
            u = j.get("usage") or {}
            r.update({
                "think_chars": len(m.get("reasoning_content") or ""),
                "text_chars": len(m.get("content") or ""),
                "reasoning_tokens": (u.get("completion_tokens_details") or {}).get("reasoning_tokens"),
                "prompt_tokens": u.get("prompt_tokens"),
                "completion_tokens": u.get("completion_tokens"),
                "finish": j["choices"][0].get("finish_reason"),
                "msg_keys": list(m.keys()),
                "tool_calls": len(m.get("tool_calls") or []),
                "text_head": (m.get("content") or "")[:120],
                "think_head": (m.get("reasoning_content") or "")[:120],
                "text_leak": bool(MARK.search(m.get("content") or "")),
            })
        else:
            chunks, t_first_think, t_first_text = 0, None, None
            lens, text_lens = [], []
            body_text, think_text = [], []
            t0 = time.time()
            for et, j in parse_sse(body):
                if et == "__done__" or et == "__event__":
                    continue
                ch = (j.get("choices") or [{}])[0]
                d = ch.get("delta") or {}
                if d.get("reasoning_content"):
                    if t_first_think is None:
                        t_first_think = round(time.time() - t0, 2)
                    chunks += 1
                    lens.append(len(d["reasoning_content"]))
                    think_text.append(d["reasoning_content"])
                if d.get("content"):
                    if t_first_text is None:
                        t_first_text = round(time.time() - t0, 2)
                    text_lens.append(len(d["content"]))
                    body_text.append(d["content"])
                u = j.get("usage") or {}
                if u.get("completion_tokens_details"):
                    r["reasoning_tokens"] = u["completion_tokens_details"].get("reasoning_tokens")
            r.update({
                "think_chars": sum(lens), "text_chars": sum(text_lens),
                "think_chunks": chunks,
                "think_avg": round(sum(lens) / chunks, 1) if chunks else 0,
                "think_max": max(lens) if lens else 0,
                "text_avg": round(sum(text_lens) / len(text_lens), 1) if text_lens else 0,
                "text_leak": bool(MARK.search("".join(body_text))),
                "text_head": "".join(body_text)[:120],
            })

    elif proto == "messages":
        if not stream:
            j = json.loads(body)
            blocks = j.get("content") or []
            think = "".join(b.get("thinking") or "" for b in blocks if b.get("type") == "thinking")
            text = "".join(b.get("text") or "" for b in blocks if b.get("type") == "text")
            u = j.get("usage") or {}
            r.update({
                "think_chars": len(think), "text_chars": len(text),
                "block_types": [b.get("type") for b in blocks],
                "thinking_has_signature": any("signature" in b for b in blocks if b.get("type") == "thinking"),
                "thinking_signature_len": max([len(b.get("signature") or "") for b in blocks if b.get("type") == "thinking"] or [0]),
                "stop_reason": j.get("stop_reason"),
                "reasoning_tokens": (u.get("output_tokens_details") or {}).get("thinking_tokens")
                                    or (u.get("output_tokens_details") or {}).get("reasoning_tokens"),
                "text_leak": bool(MARK.search(text)),
            })
        else:
            t_deltas, s_deltas, text_deltas = [], 0, []
            has_think_block = False
            t0 = time.time()
            t_first_think = t_first_text = None
            for et, j in parse_sse(body):
                if et == "__done__" or et == "__event__":
                    continue
                typ = j.get("type")
                if typ == "content_block_start":
                    blk = j.get("content_block") or {}
                    if blk.get("type") == "thinking":
                        has_think_block = True
                        r["start_signature_present"] = "signature" in blk
                        r["start_signature_len"] = len(blk.get("signature") or "")
                elif typ == "content_block_delta":
                    d = j.get("delta") or {}
                    if d.get("type") == "thinking_delta":
                        if t_first_think is None:
                            t_first_think = round(time.time() - t0, 2)
                        t_deltas.append(len(d.get("thinking") or ""))
                    elif d.get("type") == "signature_delta":
                        s_deltas += 1
                    elif d.get("type") == "text_delta":
                        if t_first_text is None:
                            t_first_text = round(time.time() - t0, 2)
                        text_deltas.append(len(d.get("text") or ""))
            n = len(t_deltas)
            r.update({
                "has_thinking_block": has_think_block,
                "think_chars": sum(t_deltas), "think_chunks": n,
                "think_avg": round(sum(t_deltas) / n, 1) if n else 0,
                "think_max": max(t_deltas) if t_deltas else 0,
                "signature_delta_count": s_deltas,
                "text_chars": sum(text_deltas),
                "text_avg": round(sum(text_deltas) / len(text_deltas), 1) if text_deltas else 0,
                "first_think_s": t_first_think, "first_text_s": t_first_text,
            })

    else:  # responses
        if not stream:
            j = json.loads(body)
            summ, txt, has_reasoning = "", "", False
            for item in j.get("output") or []:
                if item.get("type") == "reasoning":
                    has_reasoning = True
                    for s in item.get("summary") or []:
                        summ += s.get("text") or ""
                    r["reasoning_encrypted"] = item.get("encrypted_content")
                elif item.get("type") == "message":
                    for c in item.get("content") or []:
                        txt += c.get("text") or ""
            u = j.get("usage") or {}
            r.update({
                "has_reasoning_item": has_reasoning,
                "think_chars": len(summ), "text_chars": len(txt),
                "content_field": j.get("content"),
                "reasoning_tokens": (u.get("output_tokens_details") or {}).get("reasoning_tokens"),
                "text_leak": bool(MARK.search(txt)),
            })
        else:
            n, chars = 0, 0
            rt_n = 0
            for et, j in parse_sse(body):
                if et == "__done__" or et == "__event__":
                    continue
                typ = j.get("type") or ""
                if typ == "response.reasoning_summary_text.delta":
                    n += 1
                    chars += len(j.get("delta") or "")
                elif typ == "response.reasoning_text.delta":
                    rt_n += 1
            r.update({"summary_delta_count": n, "think_chars": chars,
                      "reasoning_text_delta_count": rt_n})
    return r


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--channel", required=True)
    ap.add_argument("--out", required=True)
    ap.add_argument("--cases", default="", help="逗号分隔的 case 名，留空=全部")
    a = ap.parse_args()

    key = f"{site_creds.resolve('cn', 'token')}-{a.channel}"
    want = {c.strip() for c in a.cases.split(",") if c.strip()}
    rows = []
    for case, proto, stream, payload, note in CASES:
        if want and case not in want:
            continue
        st, body, dt, _ = post(PATHS[proto], key, payload)
        row = analyze(case, proto, stream, st, body, dt)
        row.update({"channel": a.channel, "note": note})
        rows.append(row)
        print(json.dumps(row, ensure_ascii=False))

    out = Path(a.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(rows, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"[saved] {out}  cases={len(rows)}")


if __name__ == "__main__":
    main()
