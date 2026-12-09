#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""准入范围判定表：哪些脚本/测试项属于「中转站模型能力准入」，哪些剔除，哪些要新写。

判定三条件（全满足才进准入）：
  1. 能力可验证 —— 断言落在协议字段、能力开关或性能阈值上，不是日志数值/费用对账
  2. 渠道无关可重复 —— 换任意渠道+key 跑同一结论，不依赖特定渠道历史数据或抓包比对
  3. 可自动判定 —— 有明确 PASS/FAIL 或阈值，不需要人看报告下结论

裁决四档：
  KEEP       准入必跑（脚本本身即准入用例集）
  KEEP-CASE  脚本是排障探针，但里面夹着通用准入用例 —— 只跑指定维度/编号
  DROP-SCOPE 权威工具但不在准入范围（运营/对账/证据），文件保留，只是不进流水线
  DROP-FILE  一次性排障残骸，建议归档到 _attic/（按 AGENTS.md 根目录纪律）

数据源：ci/item_matrix.json。用法：
    python ci/admission_scope.py --stats
    python ci/admission_scope.py --plan        # 待生成脚本清单
    python ci/admission_scope.py --self-test
"""

from __future__ import annotations

import argparse
import json
import sys
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

KEEP, KEEP_CASE, DROP_SCOPE, DROP_FILE = "KEEP", "KEEP-CASE", "DROP-SCOPE", "DROP-FILE"

# ── 逐脚本裁决：路径 → (裁决, 理由, 保留过滤) ─────────────────────────────────
# 保留过滤：{"dims": [...]} 只留这些维度；{"ids": [...]} 只留这些编号；None = 全留
ADMISSION: dict[str, tuple[str, str, dict | None]] = {
    # ── 准入主干：交付契约层 ────────────────────────────────────────────────
    "scripts/admission_cases_vendor119.json": (
        KEEP, "119 条验收用例，覆盖 19 个官方子能力，是准入主干", None),
    "scripts/admission_vendor119_runner.py": (
        KEEP, "119 条的执行器（--only 可按条单跑）", None),
    "compatibility_suite/api_compat_probe.py": (
        KEEP, "OpenAI/Anthropic/Responses 三协议 30 例，协议兼容基线", None),
    "scripts/probe_455_thinking_absent.py": (
        KEEP, "负向面：K3 不接受 thinking 参数、code_exec 与工具互斥应报错，渠道若放行即不合格", None),
    "scripts/yujian_cache_test.py": (
        KEEP, "缓存四档口径（implicit/1h/5m/bogus_mode），ttl 与非法值必须报错", None),
    "vendor_retest/cases_vendor_retest.json": (
        KEEP, "唯一覆盖 C5 联网搜索端点与 B2 Responses 复测的用例集", None),
    "vendor_retest/run_vendor_retest.py": (
        KEEP, "上述用例集的执行器", None),
    "kimi_k3_suite/kimi-k3/test_functional.py": (
        KEEP, "厂商指导文档的 22 项功能矩阵，准入口径的原始依据", None),
    "kimi_k3_suite/kimi-k3/test_kimi_k3_models.py": (
        KEEP, "完整功能检测（60 请求），与 test_functional 互补", None),
    "scripts/probe_kimi_k31_pro_feedback.py": (
        KEEP, "多模态 base64/file_id 口径 + 结构化输出 + 缓存反馈", None),
    "scripts/probe_preserved_thinking.py": (
        KEEP, "Preserved Thinking 与工具调用并存（K3 核心特性，官方强制）", None),
    # ── 性能准入 ────────────────────────────────────────────────────────────
    "kimi_k3_suite/kimi-k3/test_kimi_k3_perf_32k.py": (
        KEEP, "32k 输入 300 输出基线，对准官方 TTFT/TPOT 阈值", None),
    "replay_bench/kimi_k3_1_300k_tpm_bench.py": (
        KEEP, "300k 入参 TPM 打满，渠道容量准入", None),
    "scripts/bench_kimi_extreme_input.py": (
        KEEP, "超长入参边界（超窗报错而非静默截断）", None),
    "replay_bench/kimi_k3_sep2_replay_bench.py": (
        KEEP, "长工具参数回放，验证中转对长 tool args 的透传", None),
    # ── 排障探针里夹着的通用准入用例：只跑指定维度 ──────────────────────────
    "scripts/admission_cases_vendor36.json": (
        KEEP_CASE, "与 119 大量重复，只保留 119 未覆盖的差集", None),
    "scripts/admission_vendor36_runner.py": (
        KEEP_CASE, "同上执行器", None),
    "scripts/缓存写入功能测试脚本.py": (
        KEEP_CASE, "缓存写入阈值属实现细节，只留缓存基础命中用例", {"dims": ["A9"]}),
    "scripts/pindu_cache_write_test.py": (
        KEEP_CASE, "与 yujian 缓存套件重复，只留 implicit 一档", {"dims": ["A9"]}),
    "scripts/kimi_k31_pro_chat_cache_acceptance.py": (
        KEEP_CASE, "C-100~C-109 验收，与 119 重叠，保留作交叉校验", None),
    "scripts/kimi_k31_cache_options_stream_test.py": (
        KEEP_CASE, "流式下的缓存 usage 回报，保留一条", None),
    "scripts/kimi_k31_stream_cache_usage_test.py": (
        KEEP_CASE, "与上一项重复，保留作对照", None),
    "scripts/cache_ttl_tier_verify.py": (
        KEEP_CASE, "5m/1h 档位，主要口径已在 yujian 里，保留作档位复核", None),
    "scripts/probe_ttft_64k_nocache.py": (
        KEEP_CASE, "64k 无缓存 TTFT，性能准入的对照基线", None),
    "scripts/probe_safety_guardrail.py": (
        KEEP_CASE, "审核滤网是否拦截（官方要求准入前关闭审核）", None),
    "scripts/probe_count_token_failed.py": (
        KEEP_CASE, "D5 token 估算端点的可用性", None),
    "scripts/probe_455_chat_maxtokens.py": (
        KEEP_CASE, "max_tokens 边界行为", None),
    "scripts/probe_484_jd_fails.py": (
        KEEP_CASE, "单渠道排障脚本，只留 Responses 流式那一条", {"dims": ["B2"]}),
    "scripts/probe_455_thinking_matrix.py": (
        KEEP_CASE, "签名矩阵排查，只留思考开/关两条", None),
    # ── 权威但不是准入：运营/对账/证据 ──────────────────────────────────────
    "scripts/fetch_newapi_logs.py": (
        DROP_SCOPE, "日志精准导出，运营对账用；准入不看日志数值", None),
    "scripts/replay_evidence_jsonl.py": (
        DROP_SCOPE, "证据回放，排查用", None),
    "scripts/seedance_video_client.py": (
        DROP_SCOPE, "视频站模型客户端，不属于被准入模型的 API 面", None),
    "scripts/probe_video_b64.py": (
        DROP_SCOPE, "同上，视频 b64 提交", None),
    "scripts/tokencn_run_all.py": (
        DROP_SCOPE, "token 网关并发压测，测的是网关不是模型能力", None),
    "scripts/channel_window_ceiling_probe.py": (
        DROP_SCOPE, "单渠道窗口上限探测，渠道侧运维结论", None),
    "scripts/space_body_ceiling_probe.py": (
        DROP_SCOPE, "同上，请求体上限", None),
    "scripts/probe_claude_opus55_cap.py": (
        DROP_SCOPE, "claude 渠道 cap 排查，非 kimi 能力面", None),
    "scripts/longctx_cache_window_probe.py": (
        DROP_SCOPE, "长上下文缓存窗口探测，结论进不了准入门槛", None),
    "scripts/channel_cache_write_matrix_test.py": (
        DROP_SCOPE, "渠道×缓存矩阵排查，一次性结论", None),
    "scripts/_probe_stream_router.py": (
        DROP_SCOPE, "流式路由内部调试，依赖具体渠道配置", None),
    "scripts/probe_three_protocols_by_channel.py": (
        DROP_SCOPE, "按渠道抓包落盘，人工研判，不是自动判定", None),
    "probe_327_three_protocols.py": (
        DROP_SCOPE, "三协议抓包（根目录必须留根的那 4 个之一），人工比对用", None),
    "probe_374_three_protocols_usage.py": (
        DROP_SCOPE, "同上，usage 字段抓包", None),
    "compatibility_suite/test_explicit_cache.py": (
        DROP_SCOPE, "显式缓存官方不支持，负向面已由 yujian/probe_455 覆盖", None),
    "scripts/admission_cases_vendor_report36.json": (
        DROP_SCOPE, "报告口径用例（证据类），不可执行，只做对账参考", None),
    # ── 一次性排障残骸：建议归档 _attic/ ───────────────────────────────────
    "scripts/gen_report_354_vs_455_thinking.py": (
        DROP_FILE, "生成对比 HTML，一次性交付物", None),
    "scripts/probe_354_vs_455_thinking.py": (
        DROP_FILE, "两渠道思维链对比排查", None),
    "scripts/extract_report_cases.py": (
        DROP_FILE, "从报告里抽用例，一次性脚本", None),
    "vendor_retest/gen_report.py": (
        DROP_FILE, "复测报告生成器", None),
    "scripts/cmp_fingerprint_354_424.py": (
        DROP_FILE, "渠道指纹差异比对", None),
    "scripts/probe_testenv_url_parse.py": (
        DROP_FILE, "测试环境 URL 解析排查", None),
    "_probe_": (DROP_FILE, "以 _ 开头的单次探针（v1 扫描时已默认排除，此处兜底）", None),
    "json_cn_": (DROP_FILE, "JSON 中文乱码排障链（8 个脚本，结论已沉淀）", None),
}

# 前缀兜底规则：路径里含这些片段就按对应裁决
PREFIX_RULES = [
    ("scripts/_probe_", DROP_FILE, "一次性排障探针（_ 前缀），结论已出，按根目录纪律应归档", None),
    ("scripts/_gap_", DROP_FILE, "缺口复测探针", None),
    ("scripts/_judge_", DROP_FILE, "判定探针", None),
    ("scripts/json_cn_", DROP_FILE, "JSON 中文乱码排障链", None),
]

# ── 待生成脚本：官方要求但仓里 0 用例 / 覆盖过薄 ──────────────────────────────
GEN_PLAN = [
    {
        "dim": "C4", "cap": "官方内置工具",
        "script": "admission_suite/c4_builtin_tools.py",
        "why": "官方托管 builtin 工具零用例：渠道若把 builtin 声明透传坏，客户端拿不到工具结果",
        "asserts": ["tools 里声明 builtin 后服务端返回 tool 调用", "结果以 role:tool 回传后能续写",
                    "未开启时声明 builtin 应 400"],
        "cost": "约 6 请求",
    },
    {
        "dim": "C6", "cap": "网页抓取端点 /v1/tools/fetch",
        "script": "admission_suite/c6_web_fetch.py",
        "why": "端点完全没测过：中转站常直接 404 或返回 HTML 而不是抽好的正文",
        "asserts": ["合法 URL 返回正文且长度 > 200 字", "非法 URL 返回 4xx 而不是 200 空串",
                    "超长页截断标记存在"],
        "cost": "约 4 请求",
    },
    {
        "dim": "D3", "cap": "自动断线重连",
        "script": "admission_suite/d3_stream_resume.py",
        "why": "长任务断流后能否按 last-event-id 续传、是否重复计费，没有任何用例",
        "asserts": ["中途断开后带 last-event-id 续传", "续传内容与一次性拉取一致",
                    "usage 不重复累加"],
        "cost": "约 4 请求 + 1 次断连",
    },
    {
        "dim": "D1", "cap": "文件问答 Files",
        "script": "admission_suite/d1_files_qa.py",
        "why": "只有 1 条，且没验删除后失效；中转站最容易在这条链上丢 file_id",
        "asserts": ["上传返回 file_id", "引用 file_id 能答出文件内容", "删除后引用报 404"],
        "cost": "约 5 请求",
    },
    {
        "dim": "D2", "cap": "Batch API",
        "script": "admission_suite/d2_batch_api.py",
        "why": "只有 1 条，没验 custom_id 对齐与批量折扣字段",
        "asserts": ["提交 jsonl 返回 batch_id", "轮询到 completed",
                    "结果行 custom_id 与输入一一对应", "费用字段体现批量折扣"],
        "cost": "约 4 请求 + 轮询",
    },
    {
        "dim": "A3", "cap": "多轮对话",
        "script": "admission_suite/a3_multi_turn.py",
        "why": "只有 1 条且只验了历史回传，长历史截断与角色顺序没验",
        "asserts": ["3 轮上下文能记住首轮信息", "assistant 历史缺失时行为符合预期",
                    "超窗历史报错而非静默丢弃"],
        "cost": "约 5 请求",
    },
    {
        "dim": "G1", "cap": "时延基线自动判定",
        "script": "admission_suite/g1_latency_baseline.py",
        "why": "现有 3 项都是单渠道排查，没有一条按官方阈值自动判 PASS/FAIL",
        "asserts": ["TTFT P50 ≤ 8s", "TTFT P95 < 30s", "TPOT P50 < 30ms", "TPOT P95 ≤ 45ms"],
        "cost": "约 10 请求",
    },
]


def lookup(path: str) -> tuple[str, str, dict | None]:
    if path in ADMISSION:
        return ADMISSION[path]
    for frag in ADMISSION:
        if frag.endswith("_") and frag in path:
            return ADMISSION[frag]
    for frag, verdict, why, _f in PREFIX_RULES:
        if path.startswith(frag):
            return verdict, why, None
    return DROP_SCOPE, "未登记：默认不进准入，待人工判读", None


def classify(items: list[dict]) -> tuple[list[dict], list[dict], dict]:
    keep, drop = [], []
    for it in items:
        verdict, why, keep_filter = lookup(it["file"])
        ok = verdict in (KEEP, KEEP_CASE)
        if ok and keep_filter:
            if "dims" in keep_filter and it["dim"] not in keep_filter["dims"]:
                ok = False
            if "ids" in keep_filter and it["id"] not in keep_filter["ids"]:
                ok = False
        rec = dict(it)
        rec["verdict"] = verdict if ok else (
            verdict if verdict in (DROP_SCOPE, DROP_FILE) else "CUT")
        rec["why"] = why
        (keep if ok else drop).append(rec)
    return keep, drop, {"keep": len(keep), "drop": len(drop)}


def file_rollup(items: list[dict]) -> list[dict]:
    """按脚本汇总：裁决、理由、总项数、进准入项数。"""
    by: dict[str, dict] = {}
    for it in items:
        f = it["file"]
        verdict, why, _ = lookup(f)
        rec = by.setdefault(f, {"file": f, "verdict": verdict, "why": why,
                                "total": 0, "keep": 0, "dims": Counter()})
        rec["total"] += 1
        rec["dims"][it["dim"]] += 1
        ok = verdict in (KEEP, KEEP_CASE)
        if ok:
            rec["keep"] += 1
    rows = list(by.values())
    for r in rows:
        r["dim_tag"] = ",".join(f"{k}" for k, _ in sorted(r["dims"].items()))
    order = {KEEP: 0, KEEP_CASE: 1, DROP_SCOPE: 2, DROP_FILE: 3}
    rows.sort(key=lambda r: (order[r["verdict"]], -r["total"], r["file"]))
    return rows


def main() -> int:
    ap = argparse.ArgumentParser(description="准入范围判定")
    ap.add_argument("--matrix", default=str(ROOT / "ci" / "item_matrix.json"))
    ap.add_argument("--stats", action="store_true")
    ap.add_argument("--plan", action="store_true")
    ap.add_argument("--self-test", action="store_true")
    args = ap.parse_args()

    if args.plan:
        for g in GEN_PLAN:
            print(f"[{g['dim']}] {g['cap']} → {g['script']}  ({g['cost']})")
        return 0

    mat = json.loads(Path(args.matrix).read_text(encoding="utf-8"))
    items = mat["items"]
    keep, drop, stats = classify(items)
    rows = file_rollup(items)

    if args.self_test:
        fails = []
        if stats["keep"] + stats["drop"] != len(items):
            fails.append("保留+剔除 != 总项数")
        # 每个 KEEP 维度都必须有可执行项，否则等于没进准入
        dims = Counter(r["dim"] for r in keep)
        for lack in ("A1", "A2", "A4", "A5", "A6", "A9", "B1", "C1", "C2"):
            if dims.get(lack, 0) < 3:
                fails.append(f"{lack} 仅 {dims.get(lack,0)} 项，过薄")
        vc = Counter(r["verdict"] for r in rows)
        print(f"项：总 {len(items)} → 准入 {stats['keep']} / 剔除 {stats['drop']}")
        print(f"脚本：{len(rows)} 个 → " + " / ".join(f"{k} {v}" for k, v in vc.items()))
        if fails:
            for f in fails:
                print("FAIL", f)
            return 1
        print("SELFTEST PASS")
        return 0

    print(f"项：总 {len(items)} → 准入 {stats['keep']} / 剔除 {stats['drop']}")
    vc = Counter(r["verdict"] for r in rows)
    print(f"脚本：{len(rows)} 个 → " + " / ".join(f"{k} {v}" for k, v in vc.items()))
    print("\n准入脚本（按项数）:")
    for r in rows:
        if r["verdict"] in (KEEP, KEEP_CASE):
            print(f"  {r['verdict']:9s} {r['keep']:3d}/{r['total']:3d}  {r['file']}")
    print("\n剔除最多的脚本:")
    for r in [x for x in rows if x["verdict"] not in (KEEP, KEEP_CASE)][:12]:
        print(f"  {r['verdict']:10s} {r['total']:3d}  {r['file']}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
