"""从供应商 HTML 测试报告机械提取用例与断言 -> admission runner 的 cases JSON。

用法（离线，不联网）：
  python scripts/extract_report_cases.py --report <报告.html> --out scripts/admission_cases_xxx.json

设计要点：
- 不手工抄任何字段。请求体/请求头逐字取自 <pre>，断言逐条按 evidence 正则解析。
- model 统一替换为 __MODEL__ 占位符（runner 运行时注入渠道模型名）。
- 模版（template-group）按文档顺序挂上其下辖用例序号，constraint 取自报告措辞
  （“必须全部通过”=all / “至少通过 1 个”=at_least_one）。
- 报告里 {{nonce_*}} 只出现在用例描述中，请求体已是落地后的实值，因此无需替换。
- 解析不出的断言不会静默丢弃：计入 warnings 并退出码 3（可据此补映射，绝不猜）。
"""
from __future__ import annotations

import argparse
import html as html_mod
import json
import re
import sys
from pathlib import Path
from typing import Any

CASE_OPEN = '<details class="case">'


def _strip(s: str) -> str:
    return html_mod.unescape(re.sub(r"<[^>]+>", "", s)).strip()


def _norm_ws(s: str) -> str:
    return re.sub(r"[ \t\u3000]+", " ", s).replace("\n", "\n").strip()


# ---------------------------------------------------------------- 断言解析

PATH_RE = r"(\$\.[^\s=]+?|\$[^\s=]*?)(?=[\s=])"


def parse_assert(status: str, kind: str, rest: str) -> dict:
    """把一条报告断言映射成 runner 可判定的结构。"""
    status = status.strip()
    optional = status == "跳过"
    a: dict[str, Any] = {"kind": kind, "status_in_report": status, "optional": optional, "raw": rest}
    rest = rest.strip()
    parts = rest.split(" · ")
    if len(parts) >= 2:
        a["desc"], ev = " · ".join(parts[:-1]).strip(), parts[-1].strip()
    else:
        a["desc"], ev = "", rest
    a["evidence"] = ev
    e = ev

    def num(x):
        try:
            return int(x)
        except (TypeError, ValueError):
            try:
                return float(x)
            except (TypeError, ValueError):
                return x

    if kind in ("http_status", "http_status_not_in"):
        m = re.match(r"status=(\d+)\s*期望\s*不属于\s*\[([^\]]+)\]$", e)
        if m:
            a["not_in"] = [int(x) for x in re.findall(r"\d+", m.group(2))]
            a["actual_status"] = int(m.group(1))
            return a
        m = re.match(r"status=(\d+)\s*期望\s*(\d+)$", e)
        if m:
            a["expect_status"] = int(m.group(2))
            a["actual_status"] = int(m.group(1))
            return a
        a["_unparsed"] = True
        return a

    if kind in ("jsonpath_exists", "jsonpath_not_exists", "jsonpath_not_empty",
                "jsonpath_gt", "jsonpath_gte", "jsonpath_eq", "jsonpath_len_gt",
                "jsonpath_contains", "jsonpath_math_compare"):
        # 各形态依次尝试
        m = re.match(r'^(\$[^\s]+?) 包含 "(.*?)"(:?(：命中|：未命中))?$', e)
        if m:
            a["path"], a["needle"] = m.group(1), m.group(2)
            return a
        m = re.match(r"^(\$[^\s]+?) 长度=(\S+) 期望 > (\d+)$", e)
        if m:
            a["path"], a["min_len"] = m.group(1), int(m.group(3))
            return a
        m = re.match(r"^(\$[^\s]+?)=(.*?) 期望 (<=|>=|<|>|=) \((\$[^\s]+?)\)=(\S+)$", e)
        if m:
            a["left"], a["cmp"], a["right"] = m.group(1), m.group(3), m.group(4)
            a["left_value"], a["right_value"] = num(m.group(2)), num(m.group(5))
            return a
        m = re.match(r"^(\$[^\s]+?)=(\S*?) 期望\s*(>=|<=|>|<)\s*(\S+)$", e)
        if m:
            a["path"], a["target"] = m.group(1), num(m.group(4))
            a["op"] = m.group(3)
            a["actual"] = m.group(2)
            return a
        m = re.match(r"^(\$[^\s=\x27\"]+)(?:\s*=\s*(.*?))?\s*期望\s*(.*)$", e)
        if m:
            a["path"] = m.group(1)
            if m.group(2) is not None:
                a["actual"] = m.group(2)
            tgt = m.group(3).strip()
            a["target"] = num(tgt) if re.fullmatch(r"-?\d+(?:\.\d+)?", tgt) else tgt
            a.setdefault("op", "eq" if kind == "jsonpath_eq" else ">")
            return a
        m = re.match(r"^(\$[^\s]+?)\s+(存在|不存在|意外存在|缺失|非空.*)$", e)
        if m:
            a["path"] = m.group(1)
            a["evidence_state"] = m.group(2)
            if kind in ("jsonpath_gt", "jsonpath_gte", "jsonpath_eq", "jsonpath_len_gt",
                        "jsonpath_contains"):
                a["_unparsed"] = True
            return a
        a["_unparsed"] = True
        return a

    if kind == "finish_reason":
        m = re.match(r"finish_reason=(\S+) 期望 (\S+)$", e)
        if m:
            a["expect"], a["actual"] = m.group(2), m.group(1)
            return a
        a["_unparsed"] = True
        return a

    if kind == "header_exists":
        m = re.match(r"header (\S+) 存在$", e, re.I)
        if m:
            a["header"] = m.group(1)
            return a
        a["_unparsed"] = True
        return a

    if kind == "sse_done":
        return a
    if kind == "sse_has_chunks":
        # 门槛取自描述（"不少于 N"）；evidence 里的 chunks=N 是本次实测值，不能当门槛
        m = re.search(r"不少于\s*(\d+)", a.get("desc") or "")
        a["min_chunks"] = int(m.group(1)) if m else 1
        a["actual_chunks"] = int(re.search(r"chunks=(\d+)", e).group(1)) if re.search(r"chunks=(\d+)", e) else None
        return a

    if kind in ("json_object", "json_schema"):
        a["schema_ok"] = "不匹配" not in e
        return a

    if kind == "usage_range":
        m = re.match(r"usage\.([\w.]+)=\S* 期望∈\[([^,\]]+),([^\]]+)\]$", e)
        if m:
            a["field"] = "usage." + m.group(1)
            a["min"], a["max"] = num(m.group(2).strip()), num(m.group(3).strip())
            return a
        a["_unparsed"] = True
        return a

    if kind == "assertion_expression":
        m = re.match(r"断言逻辑 (.*?)：(命中|未命中)$", e)
        if m:
            a["expr"], a["actual"] = m.group(1), m.group(2)
            return a
        a["_unparsed"] = True
        return a

    a["_unparsed"] = True
    return a


KIND_FIX = {
    # 报告里的 gte 在 runner 里用 jsonpath_gt + op 表达
    "jsonpath_gte": "jsonpath_gt",
}


def norm_assert_kind(a: dict) -> dict:
    if a["kind"] in KIND_FIX:
        a["kind"] = KIND_FIX[a["kind"]]
        a.setdefault("op", ">=")
    if a["kind"] == "jsonpath_gt" and a.get("op") in (None, ">"):
        a["op"] = a.get("op") or ">"
    if a["kind"] == "jsonpath_eq":
        a["op"] = "="
    return a


# ---------------------------------------------------------------- 主解析


def split_cases(t: str) -> list[tuple[int, int, str]]:
    """返回 [(start, end, inner)]，inner 为 <details class="case"> 内部 HTML。"""
    out = []
    pos = 0
    while True:
        i = t.find(CASE_OPEN, pos)
        if i < 0:
            break
        j = t.find("</details>", i)
        if j < 0:
            break
        out.append((i, j, t[i + len(CASE_OPEN):j]))
        pos = j + len("</details>")
    return out


def parse_case(inner: str) -> dict:
    def span(cls: str, s: str = inner) -> str:
        m = re.search(rf'<span class="{cls}">(.*?)</span>', s, re.S)
        return _strip(m.group(1)) if m else ""

    head = inner.split("<h4>")[0]
    idx = span("idx", head).rstrip(".")
    name = span("name", head)
    desc = span("description", head)
    status = span("status ok", head) or span("status bad", head) or span("status warn", head)
    meta = re.search(r'<p class="meta">(.*?)</p>', head, re.S)
    meta_txt = _strip(meta.group(1)) if meta else ""
    m = re.search(r"分组：([^　\n]+)", meta_txt)
    group = m.group(1).strip() if m else ""
    verdict = "通过" if status.startswith("通过") else ("未通过" if "未通过" in status else status)

    steps = []
    chunks = re.split(r"<h4>第 (\d+) 步（(.*?)）</h4>", inner)
    if len(chunks) == 1:
        # 单步用例：报告不写 <h4>第 N 步</h4>，整个 case 即 1 步
        step_blocks = [(1, "", inner.split('</p>', 1)[-1])]
    else:
        step_blocks = [(int(chunks[k]), chunks[k + 1], chunks[k + 2])
                       for k in range(1, len(chunks), 3)]
    # chunks: [前导, no, label, body, no, label, body...]
    for no, label, block in step_blocks:
        req_body = req_headers = None
        asserts_raw = []
        for hm in re.finditer(r"<h5>(.*?)</h5>(.*?)(?=<h5>|$)", block, re.S):
            title, payload = _strip(hm.group(1)), hm.group(2)
            if title == "请求体":
                pre = re.search(r"<pre>(.*?)</pre>", payload, re.S)
                if pre:
                    req_body = json.loads(html_mod.unescape(pre.group(1)))
            elif title == "请求头":
                pre = re.search(r"<pre>(.*?)</pre>", payload, re.S)
                if pre:
                    req_headers = json.loads(html_mod.unescape(pre.group(1)))
            elif title == "断言":
                for li in re.finditer(r'<li class="[^"]*">\[(通过|失败|跳过)\]\s*([a-z_]+)\s*·(.*?)</li>',
                                      payload, re.S):
                    asserts_raw.append((li.group(1), li.group(2), _strip(li.group(3))))
        if req_body is None:
            continue
        step = {"step": no, "label": label, "stream": bool(req_body.get("stream")),
                "request": {"body": req_body, "headers": req_headers or {"Content-Type": "application/json"}},
                "asserts": [norm_assert_kind(parse_assert(s, k2, r)) for s, k2, r in asserts_raw]}
        steps.append(step)

    return {"no": int(idx), "group": group, "name": name, "description": desc,
            "report_verdict": verdict, "steps": steps}


def parse_templates(t: str) -> list[dict]:
    """按文档顺序给每个模版挂上其下辖用例序号。"""
    marks = []
    for m in re.finditer(r'<summary class="template-group-heading">(.*?)</summary>', t, re.S):
        marks.append(("T", m.start(), m.group(1)))
    for m in re.finditer(r'<span class="idx">(\d+)\.</span>', t):
        marks.append(("C", m.start(), int(m.group(1))))
    marks.sort(key=lambda x: x[1])

    out: list[dict] = []
    cur: dict | None = None
    for kind, _, val in marks:
        if kind == "T":
            h = val
            name = _strip(re.search(r"<strong>(.*?)</strong>", h, re.S).group(1))
            spans = [_strip(x) for x in re.findall(r"<span[^>]*>(.*?)</span>", h, re.S)]
            constraint = "stat"
            for s in spans:
                if "必须全部通过" in s:
                    constraint = "all"
                elif "至少通过" in s:
                    constraint = "at_least_one"
            cur = {"id": f"T{len(out) + 1}", "name": name, "constraint": constraint,
                   "spans": spans, "case_nos": []}
            out.append(cur)
        elif cur is not None:
            cur["case_nos"].append(val)
    return out



def apply_calibration(doc: dict) -> list[dict]:
    """按协议层级校订报告口径（不改请求语义，只改判定标准与可回放性）。

    三层口径：
      blocking  —— OpenAI Chat Completions schema 明确定义的硬约束，违反即缺陷
      spec      —— 同上，但属"字段形态"类（如 cached_tokens 必须存在且为 0）
      advisory  —— 厂商扩展（无 OpenAI 标准可依），只记录行为、不参与判定

    为什么需要这一层：供应商报告的断言并不都是"规范"，有几处与 schema 冲突
    （写入轮要求 cached_tokens 整个字段消失，而 schema 规定该字段常驻、无命中为 0），
    直接把报告口径当标准会把"写 0 的正确实现"判成失败。
    """
    changes: list[dict] = []

    # 1) 源报告把超长 base64 折叠了，回放出来的 payload 不完整，只能跳过（不自造素材）
    skip_folded = {
        33: "源报告 HTML 将 Image_base64 折叠（请求体仅 191 字符，不含实际图片数据），"
            "不可回放；按报告口径记 SKIP，不自造素材",
        35: "源报告 HTML 将 Video_base64 截断（请求体含截断标记，payload 不完整），"
            "不可回放；按报告口径记 SKIP，不自造素材",
    }

    # 2) 用例测的字段本身不在协议标准内：整例只记录，不参与通过率与阻塞判定
    record_only = {
        36: "video_url 不在 OpenAI Chat Completions 标准内，通过与否无标准可依；"
            "本套件只记录上游实际行为，不参与通过率与阻塞判定",
    }

    # 2) 厂商扩展字段/响应头：无 OpenAI 标准可依，只记录
    advisory_paths = ("prompt_tokens_details.cache_write_tokens",
                      "cache_write_tokens",
                      "video_url")

    for c in doc["cases"]:
        no = c["no"]
        if no in skip_folded:
            for s in c["steps"]:
                s["replayable"] = False
                s["replay_note"] = skip_folded[no]
            changes.append({"case": no, "change": "mark_skip", "note": skip_folded[no]})

        if no in record_only:
            c["record_only"] = True
            c["record_note"] = record_only[no]
            changes.append({"case": no, "change": "mark_record_only",
                            "note": record_only[no]})

        for s in c["steps"]:
            body = (s.get("request") or {}).get("body") or {}
            # 3) 只有 #16 需要抬预算：#16 判的是 schema 不变式 rt<=ct，而 max_tokens=10
            #    会把 ct 钳在 10、rt 却照实报，不变式必然被截断伪影击穿；
            #    #31/#32 判的是"上限是否生效"（ct∈[10,14]），10 本身就是被测对象，不能动。
            if no == 16:
                for k in ("max_tokens", "max_completion_tokens"):
                    if body.get(k) == 10:
                        body[k] = 200
                        changes.append({"case": no, "step": s["step"],
                                        "change": f"{k} 10 -> 200",
                                        "note": "原值贴 max_tokens 截断边界，"
                                                "reasoning 会跑到预算之外，判定不可解释"})
            elif no in (31, 32):
                for k in ("max_tokens", "max_completion_tokens"):
                    if body.get(k) == 10:
                        changes.append({"case": no, "step": s["step"],
                                        "change": f"{k}=10 保持不变",
                                        "note": "本用例判的就是上限生效（ct∈[10,14]），"
                                                "10 是被测对象而非边界伪影，不校准"})

            for a in s.get("asserts", []):
                path = a.get("path") or ""
                # 4) 写入轮 cached_tokens：报告要求"不存在或为 null"，schema 要求"常在且为 0"。
                #    两者都只是"没有命中"的表达，真正要判的是"写入轮不得出现意外命中"。
                #    故改为：== 0 或省略/为 null 均通过，只有 >0 才失败。
                if (a.get("kind") == "jsonpath_not_exists"
                        and path.endswith("prompt_tokens_details.cached_tokens")):
                    a["kind"] = "jsonpath_eq"
                    a["op"] = "eq"
                    a["target"] = 0
                    a["allow_missing"] = True
                    a["severity"] = "blocking"
                    a["raw"] = ("写入轮不得出现缓存命中：cached_tokens 为 0、缺失或为 null 均通过，"
                                "只有 > 0 才判失败（写 0 与整个字段省略都是合法实现）。"
                                " · 原报告口径：" + (a.get("evidence") or "")[:80])
                    changes.append({"case": no, "step": s["step"],
                                    "change": "not_exists -> eq 0 (allow_missing)",
                                    "note": "缺字段与写 0 都不判失败，只拦真正的意外命中"})
                    continue

                # 5) 厂商扩展项降级为 advisory
                if any(p in path for p in advisory_paths) or no == 36:
                    a["severity"] = "advisory"
                elif (a.get("kind") == "header_exists"
                      and str(a.get("header") or "").lower().startswith("msh-")):
                    # Moonshot 自定义头，属"档位证据"而非协议契约；
                    # 缓存行为已由 cached_tokens / cache_write_tokens 两条判定，这里只记录
                    a["severity"] = "advisory"
                    changes.append({"case": no, "step": s["step"],
                                    "change": f"header {a.get('header')} -> advisory",
                                    "note": "厂商自定义响应头，无标准可依；缓存行为另有实参断言判定"})
                else:
                    a.setdefault("severity", "blocking")

    return changes


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--report", required=True)
    ap.add_argument("--out", required=True)
    ap.add_argument("--model-placeholder", default="__MODEL__")
    args = ap.parse_args()

    raw = Path(args.report).read_text(encoding="utf-8", errors="replace")
    raw = re.sub(r"(?is)<style.*?</style>", "", raw)
    raw = re.sub(r"(?is)<script.*?</script>", "", raw)

    cases = [parse_case(inner) for _, _, inner in split_cases(raw)]
    cases = [c for c in cases if c["steps"]]
    cases.sort(key=lambda c: c["no"])

    warnings = []
    for c in cases:
        for s in c["steps"]:
            for a in s["asserts"]:
                if a.get("_unparsed"):
                    warnings.append(f"#{c['no']} step{s['step']} {a['kind']} 未解析: {a['evidence'][:90]}")
                if a["kind"] in ("jsonpath_exists", "jsonpath_not_exists", "jsonpath_not_empty",
                                 "jsonpath_gt", "jsonpath_eq", "jsonpath_len_gt",
                                 "jsonpath_contains") and not a.get("path"):
                    warnings.append(f"#{c['no']} step{s['step']} {a['kind']} 缺 path: {a['evidence'][:90]}")
                if a["kind"] == "jsonpath_math_compare" and not (a.get("left") and a.get("right")):
                    warnings.append(f"#{c['no']} step{s['step']} math_compare 缺路径: {a['evidence'][:90]}")
            # model 占位
            def walk(node):
                if isinstance(node, dict):
                    return {k: (args.model_placeholder if k == "model" and isinstance(v, str) else walk(v))
                            for k, v in node.items()}
                if isinstance(node, list):
                    return [walk(x) for x in node]
                return node
            s["request"]["body"] = walk(s["request"]["body"])

    doc = {
        "meta": {
            "source_report": Path(args.report).name,
            "protocol": "openai_chat",
            "source_model_id": "kimi-k3",
            "total_cases": len(cases),
            "total_steps": sum(len(c["steps"]) for c in cases),
            "note": "请求体与断言机械提取自供应商报告；model 已替换为 __MODEL__；"
                    "报告里 {{nonce_*}} 只出现在用例描述中，请求体已是落地后的实值。",
            "extractor": "extract_report_cases.py",
        },
        "templates": parse_templates(raw),
        "cases": cases,
    }

    changes = apply_calibration(doc)
    doc["meta"]["calibration_count"] = len(changes)
    doc["meta"]["calibration"] = changes
    doc["meta"]["note"] = (
        "请求体与断言机械提取自供应商报告；model 已替换为 __MODEL__；"
        "报告里 {{nonce_*}} 只出现在用例描述中，请求体已是落地后的实值。"
        "此份是按三层口径校订后的版本（blocking/spec 判定，advisory 只记录），"
        "校订项见 meta.calibration，原始口径见各断言 raw 字段。"
    )

    Path(args.out).write_text(json.dumps(doc, ensure_ascii=False, indent=1), encoding="utf-8")

    print(f"用例 {len(cases)} / 步骤 {doc['meta']['total_steps']} / 断言 "
          f"{sum(len(s['asserts']) for c in cases for s in c['steps'])}")
    print("模版:", [(t["name"], t["constraint"]) for t in doc["templates"]])
    for ch in changes:
        loc = f"#{ch['case']}" + (f" step{ch['step']}" if "step" in ch else "")
        print(f"  [校准] {loc}: {ch['change']} —— {ch['note'][:60]}")
    print(f"校准 {len(changes)} 项")
    if warnings:
        print(f"\n!! {len(warnings)} 条解析告警")
        for w in warnings:
            print("  -", w)
        return 3
    print("全部断言解析成功")
    return 0


if __name__ == "__main__":
    sys.exit(main())
