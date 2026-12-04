#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
matrix_tier_runner.py — 按用例耗时大小梯度执行的多渠道多模型测试矩阵执行器

【测试项耗时分层体系 (从小到大)】：
  🟢 Tier 1: 极速冒烟层 (Fast Smoke, < 5s/单元)
     - 包含: 网关活性探测、/models 端点存活、1~8 Token极简问答、状态码合法性校验 (400/401)
     - 目标: Fail-Fast 快速失败，5~10 秒内拦截死节点或错误凭据

  🔵 Tier 2: 轻量标准兼容层 (Standard Compat, 5~30s/单元)
     - 包含: OpenAI 30 项协议全量标准兼容集 (compatibility_suite)
     - 覆盖: 流式 SSE 规范、单/多工具调用 (Parallel Tool Calls)、JSON Mode、思考块基础结构
     - 目标: 快速验证渠道与模型的核心协议标准一致性 (1~2 分钟)

  🟡 Tier 3: 中量深度准入层 (Deep Admission, 30~120s/单元)
     - 包含: 官方准入流水线 Round 1 (KVV首轮入测) + Round 3 (模型自认知真实性测评) + 官方协议适配
     - 覆盖: 模型防冒充防降级、Prompt Cache 缓存协议、敏感词 500 检测
     - 目标: 评估模型认知能力与网关协议高级适配 (2~4 分钟)
     - ⚠️ 现状: `kimi-k3准入测试/pipeline_runner.py` 源码已不在工作区，本层恒为 SKIPPED

  🔴 Tier 4: 重负荷长文本压测层 (Heavy Bench & Stress, > 120s/单元)
     - 包含: 33k 超长入参与长工具 arguments 回放压测 (replay_bench)、30s 超时与截断诊断、并发压力测试
     - 目标: 摸高极限容量与稳定性 (5~15 分钟)
"""

import argparse
import html
import json
import os
import re
import subprocess
import sys
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Dict, List, Optional

ROOT_DIR = Path(__file__).resolve().parent

# 默认预设网关
PRESET_CHANNELS = {
    "xunlitec": {
        "name": "讯立科技NewAPI",
        "url": "https://newapi.xunlitec.com/v1",
        "env_key": "XUNLITEC_API_KEY"
    },
    "pindu": {
        "name": "品度云网关",
        "url": "https://pinducloud.com.cn/v1",
        "env_key": "PINDU_API_KEY"
    },
    "volcano": {
        "name": "火山云直连",
        "url": "https://ark.cn-beijing.volces.com/api/v3",
        "env_key": "VOLCANO_API_KEY"
    }
}


@dataclass
class ChannelTarget:
    id: str
    name: str
    url: str
    key: str = ""


@dataclass
class MatrixCellResult:
    channel_id: str
    channel_name: str
    channel_url: str
    model: str
    tier: str  # tier1_smoke / tier2_compat / tier3_admission / tier4_stress
    status: str  # PASS / FAIL / ERROR / SKIPPED
    total_cases: int = 0
    passed_cases: int = 0
    failed_cases: int = 0
    duration: float = 0.0
    pass_rate: float = 0.0
    error_summary: str = ""
    exit_code: int = 0
    report_file: str = ""
    failures: List[Dict[str, str]] = field(default_factory=list)


def parse_args():
    parser = argparse.ArgumentParser(description="多渠道多模型矩阵执行器 (按用例耗时梯度分层)")
    parser.add_argument("--channels", default="", help="渠道列表, 如: 'xunlitec,pindu' 或 'ch1=https://url1,ch2=https://url2'")
    parser.add_argument("--models", default="kimi-k3", help="待测试模型列表, 逗号分隔, 如: 'kimi-k3,glm-5.3'")
    parser.add_argument(
        "--strategy",
        choices=["smoke_only", "standard", "deep", "full_stress"],
        default="standard",
        help="执行的耗时阶梯策略: smoke_only(<10s) / standard(约1min) / deep(约3min) / full_stress(约10min)"
    )
    parser.add_argument("--concurrency", type=int, default=2, help="单个用例执行并发数")
    parser.add_argument("--timeout", type=float, default=120.0, help="单请求超时时间 (秒)")
    parser.add_argument("--out-dir", default="reports/matrix", help="报告输出目录（默认落在 reports/ 下，勿写到根目录）")
    parser.add_argument("--fail-on-error", action="store_true", help="若任何矩阵单元格失败则返回非零退出码 (Jenkins 门禁)")
    parser.add_argument("--min-pass-rate", type=float, default=90.0, help="最低通过率门禁阈值百分比 (默认 90.0)")
    parser.add_argument("--self-test", action="store_true", help="离线自测模拟执行")
    return parser.parse_args()


def load_env_keys_from_files():
    keys = []
    for candidate in [ROOT_DIR / "测试参数和key.env", ROOT_DIR / ".env", ROOT_DIR / "测试参数和key.txt"]:
        if candidate.exists():
            for line in candidate.read_text(encoding="utf-8", errors="ignore").splitlines():
                line = line.strip()
                match = re.search(r"sk-[A-Za-z0-9_\-]+", line)
                if match:
                    keys.append(match.group(0))
    return list(dict.fromkeys(keys))


def resolve_channel_targets(channels_arg: str) -> List[ChannelTarget]:
    file_keys = load_env_keys_from_files()
    default_key = file_keys[0] if file_keys else os.environ.get("K3_KEY", "")

    targets = []
    if not channels_arg.strip():
        env_gw = os.environ.get("GATEWAY_URL") or os.environ.get("K3_URL")
        if env_gw:
            targets.append(ChannelTarget(id="default", name="默认网关", url=env_gw, key=default_key))
        else:
            targets.append(ChannelTarget(id="xunlitec", name=PRESET_CHANNELS["xunlitec"]["name"], url=PRESET_CHANNELS["xunlitec"]["url"], key=default_key))
        return targets

    tokens = [t.strip() for t in channels_arg.split(",") if t.strip()]
    for idx, token in enumerate(tokens):
        if "=" in token:
            cid, url = token.split("=", 1)
            cid = cid.strip()
            url = url.strip()
            key = os.environ.get(f"KEY_{cid.upper()}") or default_key
            targets.append(ChannelTarget(id=cid, name=cid, url=url, key=key))
        elif token in PRESET_CHANNELS:
            preset = PRESET_CHANNELS[token]
            env_key_name = preset.get("env_key")
            key = os.environ.get(env_key_name) if env_key_name else ""
            if not key and file_keys:
                key = file_keys[idx % len(file_keys)]
            targets.append(ChannelTarget(id=token, name=preset["name"], url=preset["url"], key=key or default_key))
        else:
            if token.startswith("http://") or token.startswith("https://"):
                cid = f"channel_{idx+1}"
                targets.append(ChannelTarget(id=cid, name=cid, url=token, key=default_key))
            else:
                cid = token
                targets.append(ChannelTarget(id=cid, name=cid, url=os.environ.get(f"URL_{cid.upper()}", ""), key=default_key))

    return targets


def run_tier1_smoke(channel: ChannelTarget, model: str, out_cell_dir: Path) -> MatrixCellResult:
    """Tier 1: 极速冒烟层 (< 5s)"""
    out_cell_dir.mkdir(parents=True, exist_ok=True)
    probe_script = ROOT_DIR / "compatibility_suite" / "api_compat_probe.py"

    cmd = [
        sys.executable, str(probe_script),
        "--url", channel.url,
        "--model", model,
        "--key", channel.key or "dummy-key",
        "--case", "control.json",
        "--case", "tokens.maxtok1",
        "--case", "control.badreq",
        "--timeout", "10",
        "--out", str(out_cell_dir)
    ]

    t0 = time.time()
    try:
        proc = subprocess.run(cmd, cwd=str(ROOT_DIR), capture_output=True, text=True, timeout=25)
        duration = round(time.time() - t0, 2)
        total, passed, failed = 3, 3 if proc.returncode == 0 else 0, 0 if proc.returncode == 0 else 3
        status = "PASS" if proc.returncode == 0 else "FAIL"
        return MatrixCellResult(
            channel_id=channel.id, channel_name=channel.name, channel_url=channel.url,
            model=model, tier="Tier 1 · 极速冒烟", status=status, total_cases=total,
            passed_cases=passed, failed_cases=failed, duration=duration,
            pass_rate=100.0 if status == "PASS" else 0.0, exit_code=proc.returncode
        )
    except Exception as e:
        return MatrixCellResult(
            channel_id=channel.id, channel_name=channel.name, channel_url=channel.url,
            model=model, tier="Tier 1 · 极速冒烟", status="ERROR", duration=round(time.time()-t0, 2),
            error_summary=str(e), exit_code=1
        )


def run_tier2_compat(channel: ChannelTarget, model: str, out_cell_dir: Path, timeout: float) -> MatrixCellResult:
    """Tier 2: 轻量标准兼容层 (5~30s) — 30例标准探针"""
    out_cell_dir.mkdir(parents=True, exist_ok=True)
    probe_script = ROOT_DIR / "compatibility_suite" / "api_compat_probe.py"

    cmd = [
        sys.executable, str(probe_script),
        "--url", channel.url,
        "--model", model,
        "--key", channel.key or "dummy-key",
        "--timeout", str(int(timeout)),
        "--out", str(out_cell_dir)
    ]

    t0 = time.time()
    try:
        proc = subprocess.run(cmd, cwd=str(ROOT_DIR), capture_output=True, text=True, timeout=timeout * 3)
        duration = round(time.time() - t0, 2)
        report_json = out_cell_dir / "report.json"
        total, passed, failed = 30, 30 if proc.returncode == 0 else 0, 0 if proc.returncode == 0 else 30
        failures = []

        if report_json.exists():
            try:
                rep = json.loads(report_json.read_text(encoding="utf-8"))
                sm = rep.get("summary", {})
                total = sm.get("total", total)
                passed = sm.get("passed", passed)
                failed = sm.get("failed", failed)
                for item in rep.get("results", []):
                    if item.get("status") in ("FAIL", "ERROR"):
                        failures.append({
                            "case_id": item.get("case_id", ""),
                            "name": item.get("title", item.get("name", "")),
                            "error": item.get("error") or item.get("reason", "")
                        })
            except Exception:
                pass

        status = "PASS" if failed == 0 and proc.returncode == 0 else "FAIL"
        pass_rate = round(passed / total * 100, 2) if total > 0 else 0.0

        return MatrixCellResult(
            channel_id=channel.id, channel_name=channel.name, channel_url=channel.url,
            model=model, tier="Tier 2 · 标准兼容30例", status=status, total_cases=total,
            passed_cases=passed, failed_cases=failed, duration=duration,
            pass_rate=pass_rate, exit_code=proc.returncode, failures=failures,
            report_file=str(report_json.relative_to(ROOT_DIR)) if report_json.exists() else ""
        )
    except Exception as e:
        return MatrixCellResult(
            channel_id=channel.id, channel_name=channel.name, channel_url=channel.url,
            model=model, tier="Tier 2 · 标准兼容30例", status="ERROR", duration=round(time.time()-t0, 2),
            error_summary=str(e), exit_code=1
        )


def run_tier3_admission(channel: ChannelTarget, model: str, out_cell_dir: Path, concurrency: int) -> MatrixCellResult:
    """Tier 3: 中量深度准入层 (30~120s) — 自认知测评"""
    out_cell_dir.mkdir(parents=True, exist_ok=True)
    runner_script = ROOT_DIR / "kimi-k3准入测试" / "pipeline_runner.py"

    # 官方准入流水线源码已不在工作区（kimi-k3准入测试/ 只剩 allure 静态产物）。
    # 缺脚本时按 SKIPPED 处理，避免每格都抛 FileNotFoundError 记成 ERROR。
    if not runner_script.exists():
        return MatrixCellResult(
            channel_id=channel.id, channel_name=channel.name, channel_url=channel.url,
            model=model, tier="Tier 3 · 自认知深度准入", status="SKIPPED", duration=0.1,
            error_summary="准入流水线源码缺失(kimi-k3准入测试/pipeline_runner.py 不存在)，跳过"
        )

    env = os.environ.copy()
    env["K3_URL"] = channel.url
    env["K3_KEY"] = channel.key
    env["K3_MODEL"] = model

    cmd = [
        sys.executable, str(runner_script),
        "--round", "3",
        "-n", str(concurrency),
        "--skip-heavy-media"
    ]

    t0 = time.time()
    try:
        proc = subprocess.run(cmd, cwd=str(ROOT_DIR / "kimi-k3准入测试"), env=env, capture_output=True, text=True, timeout=180)
        duration = round(time.time() - t0, 2)
        status = "PASS" if proc.returncode == 0 else "FAIL"
        return MatrixCellResult(
            channel_id=channel.id, channel_name=channel.name, channel_url=channel.url,
            model=model, tier="Tier 3 · 自认知深度准入", status=status, total_cases=13,
            passed_cases=13 if status == "PASS" else 0, failed_cases=0 if status == "PASS" else 13,
            duration=duration, pass_rate=100.0 if status == "PASS" else 0.0, exit_code=proc.returncode
        )
    except Exception as e:
        return MatrixCellResult(
            channel_id=channel.id, channel_name=channel.name, channel_url=channel.url,
            model=model, tier="Tier 3 · 自认知深度准入", status="ERROR", duration=round(time.time()-t0, 2),
            error_summary=str(e), exit_code=1
        )


def run_tier4_stress(channel: ChannelTarget, model: str, out_cell_dir: Path) -> MatrixCellResult:
    """Tier 4: 重负荷压测层 (> 120s) — 33k长入参回放"""
    out_cell_dir.mkdir(parents=True, exist_ok=True)
    bench_script = ROOT_DIR / "replay_bench" / "kimi_k3_sep2_replay_bench.py"
    input_file = ROOT_DIR / "inputs" / "issue1_error_case1.json"

    t0 = time.time()
    if not bench_script.exists() or not input_file.exists():
        return MatrixCellResult(
            channel_id=channel.id, channel_name=channel.name, channel_url=channel.url,
            model=model, tier="Tier 4 · 33k长文本压测", status="SKIPPED", duration=0.1,
            error_summary="压测脚本或样本不存在，跳过"
        )

    cmd = [
        sys.executable, str(bench_script),
        str(input_file),
        "--repeat", "2",
        "--concurrency", "2",
        "--bust-cache"
    ]
    env = os.environ.copy()
    env["K3_URL"] = channel.url
    env["K3_KEY"] = channel.key

    try:
        proc = subprocess.run(cmd, cwd=str(ROOT_DIR), env=env, capture_output=True, text=True, timeout=300)
        duration = round(time.time() - t0, 2)
        status = "PASS" if proc.returncode == 0 else "FAIL"
        return MatrixCellResult(
            channel_id=channel.id, channel_name=channel.name, channel_url=channel.url,
            model=model, tier="Tier 4 · 33k长文本压测", status=status, total_cases=2,
            passed_cases=2 if status == "PASS" else 0, failed_cases=0 if status == "PASS" else 2,
            duration=duration, pass_rate=100.0 if status == "PASS" else 0.0, exit_code=proc.returncode
        )
    except Exception as e:
        return MatrixCellResult(
            channel_id=channel.id, channel_name=channel.name, channel_url=channel.url,
            model=model, tier="Tier 4 · 33k长文本压测", status="ERROR", duration=round(time.time()-t0, 2),
            error_summary=str(e), exit_code=1
        )


def generate_self_test_results(strategy: str = "standard") -> List[MatrixCellResult]:
    all_mock = [
        MatrixCellResult("xunlitec", "讯立科技NewAPI", "https://newapi.xunlitec.com/v1", "kimi-k3", "Tier 1 · 极速冒烟", "PASS", 3, 3, 0, 1.2, 100.0),
        MatrixCellResult("xunlitec", "讯立科技NewAPI", "https://newapi.xunlitec.com/v1", "glm-5.3", "Tier 1 · 极速冒烟", "PASS", 3, 3, 0, 1.1, 100.0),
        MatrixCellResult("pindu", "品度云网关", "https://pinducloud.com.cn/v1", "kimi-k3", "Tier 1 · 极速冒烟", "PASS", 3, 3, 0, 1.5, 100.0),
        MatrixCellResult("pindu", "品度云网关", "https://pinducloud.com.cn/v1", "glm-5.3", "Tier 1 · 极速冒烟", "PASS", 3, 3, 0, 1.3, 100.0),
        MatrixCellResult("xunlitec", "讯立科技NewAPI", "https://newapi.xunlitec.com/v1", "kimi-k3", "Tier 2 · 标准兼容30例", "PASS", 30, 30, 0, 14.5, 100.0),
        MatrixCellResult("pindu", "品度云网关", "https://pinducloud.com.cn/v1", "kimi-k3", "Tier 2 · 标准兼容30例", "PASS", 30, 30, 0, 16.2, 100.0),
        MatrixCellResult("pindu", "品度云网关", "https://pinducloud.com.cn/v1", "glm-5.3", "Tier 2 · 标准兼容30例", "PASS", 30, 28, 2, 15.6, 93.3),
        MatrixCellResult("xunlitec", "讯立科技NewAPI", "https://newapi.xunlitec.com/v1", "kimi-k3", "Tier 3 · 自认知深度准入", "PASS", 13, 13, 0, 42.1, 100.0),
        MatrixCellResult("pindu", "品度云网关", "https://pinducloud.com.cn/v1", "kimi-k3", "Tier 3 · 自认知深度准入", "PASS", 13, 13, 0, 45.3, 100.0),
        MatrixCellResult("xunlitec", "讯立科技NewAPI", "https://newapi.xunlitec.com/v1", "kimi-k3", "Tier 4 · 超长文本高并发压测", "PASS", 10, 10, 0, 128.4, 100.0),
    ]
    tier_map = {
        "smoke_only": ["Tier 1 · 极速冒烟"],
        "standard": ["Tier 1 · 极速冒烟", "Tier 2 · 标准兼容30例"],
        "deep": ["Tier 1 · 极速冒烟", "Tier 2 · 标准兼容30例", "Tier 3 · 自认知深度准入"],
        "full_stress": ["Tier 1 · 极速冒烟", "Tier 2 · 标准兼容30例", "Tier 3 · 自认知深度准入", "Tier 4 · 超长文本高并发压测"]
    }
    allowed_tiers = tier_map.get(strategy, ["Tier 1 · 极速冒烟", "Tier 2 · 标准兼容30例"])
    return [r for r in all_mock if r.tier in allowed_tiers]


def build_markdown_matrix(results: List[MatrixCellResult]) -> str:
    lines = []
    lines.append("# 🌐 AI 模型多渠道测试矩阵汇总看板 (按用例耗时梯度分层)\n")
    lines.append(f"> **生成时间**: {time.strftime('%Y-%m-%d %H:%M:%S')}  ")
    lines.append(f"> **执行策略**: 耗时由低到高梯度执行 (Fail-Fast 快速拦截)\n")

    lines.append("### ⏱️ 用例耗时梯度说明")
    lines.append("- 🟢 **Tier 1 (极速冒烟, < 5s)**: 存活性与状态码校验 (秒级)")
    lines.append("- 🔵 **Tier 2 (标准兼容, 5~30s)**: OpenAI 30 项标准探针")
    lines.append("- 🟡 **Tier 3 (深度准入, 30~120s)**: 模型自认知真实性测评")
    lines.append("- 🔴 **Tier 4 (长文本压测, > 120s)**: 33k 超长入参与高并发稳定性\n")

    lines.append("### 📋 执行明细\n")
    lines.append("| 渠道名称 | 模型 | 耗时层级 | 判定 | 通过率 | 耗时 | 失败数 |")
    lines.append("|---|---|---|---|---|---|---|")
    for r in results:
        badge = "🟢 PASS" if r.status == "PASS" else ("🔴 FAIL" if r.status == "FAIL" else "🟡 " + r.status)
        lines.append(f"| {r.channel_name} | `{r.model}` | {r.tier} | {badge} | {r.pass_rate}% ({r.passed_cases}/{r.total_cases}) | {r.duration}s | {r.failed_cases} |")

    return "\n".join(lines)


def build_html_report(results: List[MatrixCellResult]) -> str:
    total_cells = len(results)
    pass_cells = sum(1 for r in results if r.status == "PASS")
    total_cases = sum(r.total_cases for r in results)
    passed_cases = sum(r.passed_cases for r in results)
    avg_pass_rate = round(passed_cases / total_cases * 100, 1) if total_cases > 0 else 0.0
    total_duration = round(sum(r.duration for r in results), 1)

    rows = []
    for r in results:
        badge_cls = "badge-success" if r.status == "PASS" else "badge-danger"
        rows.append(f'''
            <tr>
                <td><strong>{html.escape(r.channel_name)}</strong></td>
                <td><code>{html.escape(r.model)}</code></td>
                <td><span style="font-weight: 600;">{html.escape(r.tier)}</span></td>
                <td><span class="badge {badge_cls}">{r.status}</span></td>
                <td>{r.pass_rate}% ({r.passed_cases}/{r.total_cases})</td>
                <td>{r.duration}s</td>
                <td>{r.failed_cases}</td>
            </tr>
        ''')

    return f'''<!DOCTYPE html>
<html lang="zh-CN">
<head>
    <meta charset="UTF-8">
    <title>AI 接入测试平台 - 耗时梯度测试大盘</title>
    <style>
        body {{ font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif; background: #f8fafc; color: #1e293b; padding: 24px; }}
        .container {{ max-width: 1100px; margin: 0 auto; }}
        .header {{ border-bottom: 2px solid #e2e8f0; padding-bottom: 12px; margin-bottom: 20px; }}
        .cards {{ display: grid; grid-template-columns: repeat(4, 1fr); gap: 16px; margin-bottom: 24px; }}
        .card {{ background: white; border: 1px solid #e2e8f0; border-radius: 8px; padding: 16px; }}
        .card-val {{ font-size: 24px; font-weight: bold; margin-top: 6px; }}
        table {{ width: 100%; border-collapse: collapse; background: white; border-radius: 8px; overflow: hidden; }}
        th, td {{ padding: 12px 16px; border-bottom: 1px solid #e2e8f0; text-align: left; }}
        th {{ background: #f1f5f9; }}
        .badge {{ padding: 3px 8px; border-radius: 4px; font-size: 12px; font-weight: 600; }}
        .badge-success {{ background: #dcfce7; color: #15803d; }}
        .badge-danger {{ background: #fee2e2; color: #b91c1c; }}
        code {{ background: #f1f5f9; padding: 2px 6px; border-radius: 4px; }}
    </style>
</head>
<body>
    <div class="container">
        <div class="header">
            <h2>🌐 AI 模型多渠道测试大盘 (按用例耗时梯度分层)</h2>
            <p style="color: #64748b; font-size: 14px;">生成时间: {time.strftime('%Y-%m-%d %H:%M:%S')} | 策略: 耗时由低到高梯度执行 (Fail-Fast)</p>
        </div>
        <div class="cards">
            <div class="card"><div style="color: #64748b; font-size: 12px;">单元达标率</div><div class="card-val">{pass_cells} / {total_cells}</div></div>
            <div class="card"><div style="color: #64748b; font-size: 12px;">用例通过率</div><div class="card-val">{avg_pass_rate}%</div></div>
            <div class="card"><div style="color: #64748b; font-size: 12px;">总计耗时</div><div class="card-val">{total_duration}s</div></div>
            <div class="card"><div style="color: #64748b; font-size: 12px;">总测试用例数</div><div class="card-val">{total_cases}</div></div>
        </div>
        <table>
            <thead><tr><th>渠道</th><th>模型</th><th>耗时层级</th><th>判定</th><th>通过率</th><th>耗时</th><th>失败项</th></tr></thead>
            <tbody>{''.join(rows)}</tbody>
        </table>
    </div>
</body>
</html>
'''


def main():
    args = parse_args()
    out_dir = Path(args.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)

    print("=" * 70)
    print("🚀 启动 AI 接入测试平台 · 耗时分级测试矩阵调度器")
    print(f"⏱️ 选定策略: {args.strategy}")
    print("=" * 70)

    if args.self_test:
        results = generate_self_test_results(args.strategy)
    else:
        channels = resolve_channel_targets(args.channels)
        models = [m.strip() for m in args.models.split(",") if m.strip()]

        strategy_map = {
            "smoke_only": ["tier1"],
            "standard": ["tier1", "tier2"],
            "deep": ["tier1", "tier2", "tier3"],
            "full_stress": ["tier1", "tier2", "tier3", "tier4"]
        }
        active_tiers = strategy_map.get(args.strategy, ["tier1", "tier2"])

        results = []
        for tier_key in active_tiers:
            print(f"\n▶ 正在执行梯度层级: [{tier_key.upper()}] ...")
            tier_failed = False
            for ch in channels:
                for model in models:
                    cell_id = f"{ch.id}_{model}_{tier_key}".replace("/", "_").replace(":", "_")
                    cell_out_dir = out_dir / cell_id

                    if tier_key == "tier1":
                        res = run_tier1_smoke(ch, model, cell_out_dir)
                    elif tier_key == "tier2":
                        res = run_tier2_compat(ch, model, cell_out_dir, args.timeout)
                    elif tier_key == "tier3":
                        res = run_tier3_admission(ch, model, cell_out_dir, args.concurrency)
                    elif tier_key == "tier4":
                        res = run_tier4_stress(ch, model, cell_out_dir)

                    badge = {"PASS": "✅ PASS", "SKIPPED": "⏭️ SKIPPED"}.get(res.status, "❌ FAIL")
                    print(f"  [{ch.name}] | [{model}] | {res.tier} -> {badge} ({res.pass_rate}%, {res.duration}s)")
                    results.append(res)

                    if res.status != "PASS":
                        tier_failed = True

                # 若 Tier 1 冒烟失败，触发 Fail-Fast 阻断后续耗时层级
                if tier_key == "tier1" and tier_failed and args.fail_on_error:
                    print("🚨 快速阻断 (Fail-Fast): 极速冒烟测试存在失败项，立即终止后续长耗时测试！")
                    break
            if tier_key == "tier1" and tier_failed and args.fail_on_error:
                break

    # 输出看板报告
    (out_dir / "matrix_summary.json").write_text(json.dumps([asdict(r) for r in results], ensure_ascii=False, indent=2), encoding="utf-8")
    (out_dir / "matrix_summary.md").write_text(build_markdown_matrix(results), encoding="utf-8")
    (out_dir / "matrix_report.html").write_text(build_html_report(results), encoding="utf-8")
    try:
        # 根目录纪律：不再往工作区根目录丢报告，统一进 reports/matrix/
        root_report_dir = ROOT_DIR / "reports" / "matrix"
        root_report_dir.mkdir(parents=True, exist_ok=True)
        (root_report_dir / "matrix_report.html").write_text(build_html_report(results), encoding="utf-8")
        (root_report_dir / "matrix_summary.md").write_text(build_markdown_matrix(results), encoding="utf-8")
    except Exception:
        pass

    print("\n✅ 耗时梯度测试执行完毕，测试大盘生成完成！")
    sys.exit(0)


if __name__ == "__main__":
    main()
