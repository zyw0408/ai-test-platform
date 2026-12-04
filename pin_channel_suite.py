#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""主站定渠道测试套件 (Main-Site Pinned-Channel Test Suite).

设计目标
--------
在 Jenkins 容器内，基于「管理员 PAT + 渠道号」对主站 (NewAPI 网关) 执行**定向渠道**测试：

1. 凭据分层（两类凭据职责不同，缺一不可）：
   - PAT（`NEWAPI_ADMIN_ACCESS_TOKEN` 等）：只能访问 `/api/*` 管理接口，
     用于「渠道元数据预检」与「日志闭环核验」。直接当推理 Key 会 401。
   - 管理员 SK Key（`NEWAPI_ADMIN_KEY`，形如 `sk-xxxx`）：只能用于 `/v1/*` 推理，
     拼接 `-<渠道号>` 后成为 **渠道钉住 Key (pinned key)**。
2. 定渠道机制：`sk-<adminKeyBody>-<ChannelId>`，由 NewAPI `middleware/auth.go`
   解析 `parts[1]` 后 `AddPin(...)`，强制请求落到指定渠道。
3. 四层验证（逐层 Fail-Fast）：
   - L0 预检：渠道存在、状态启用、模型在渠道模型列表内
   - L1 冒烟：定渠道 1-token 探活，抓取 `X-Oneapi-Request-Id`
   - L2 兼容：调用 compatibility_suite/api_compat_probe.py 标准用例（钉住 Key）
   - L3 闭环：用 PAT 按 `request_id` 回查日志，核验 `channel == 目标渠道`
     且 `other.admin_info.use_channel` 含目标渠道 —— 证明确实命中而非普通轮询
4. 报告：`reports/<渠道号>_定渠道测试.html` + 同名 .md/.json

用法
----
  export NEWAPI_ADMIN_ACCESS_TOKEN='<PAT>'
  export NEWAPI_ADMIN_KEY='sk-<adminKey>'
  python3 pin_channel_suite.py --channel 391
  python3 pin_channel_suite.py --channel 391 --model kimi-k3.1-pro --strategy compat
"""

import argparse
import html
import json
import os
import re
import subprocess
import sys
import time
import urllib.error
import urllib.request
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

ROOT_DIR = Path(__file__).resolve().parent
REPORTS_DIR = ROOT_DIR / "reports"
PROBE_SCRIPT = ROOT_DIR / "compatibility_suite" / "api_compat_probe.py"

DEFAULT_BASE_URL = "https://pinducloud.com.cn"
DEFAULT_TIMEOUT = 180.0

# 退出码约定（与 Jenkins 门禁脚本对齐）
EXIT_OK = 0
EXIT_PRECONDITION = 2          # 缺少 PAT/Key、鉴权失败
EXIT_CHANNEL_DISABLED = 4      # 渠道禁用
EXIT_MODEL_MISMATCH = 5        # 模型不在渠道支持列表
EXIT_SMOKE_FAIL = 6            # 冒烟探活失败
EXIT_GATE_FAIL = 7             # 通过率未达门禁
EXIT_NO_CHANNEL = 10           # 未指定渠道号


# --------------------------------------------------------------------------- 凭据
def get_pat(explicit: Optional[str] = None) -> str:
    """获取管理员 PAT（管理接口 /api/* 专用）。"""
    for candidate in (
        explicit,
        os.getenv("NEWAPI_ADMIN_ACCESS_TOKEN"),
        os.getenv("PAT"),
        os.getenv("PINDU_PAT"),
        os.getenv("NEWAPI_ADMIN_PAT"),
    ):
        if candidate and candidate.strip():
            return candidate.strip()
    return ""


def get_admin_key(explicit: Optional[str] = None) -> str:
    """获取管理员 SK Key（推理接口 /v1/* 专用，用于拼接渠道钉住 Key）。"""
    for candidate in (
        explicit,
        os.getenv("NEWAPI_ADMIN_KEY"),
        os.getenv("ADMIN_KEY"),
        os.getenv("NEWAPI_ADMIN_TOKEN"),
        os.getenv("NEWAPI_KEY"),
    ):
        if candidate and candidate.strip():
            return candidate.strip()
    return ""


def build_pinned_key(admin_key: str, channel_id: int) -> str:
    """剥离历史渠道后缀并附加目标渠道号：sk-xxx -> sk-xxx-<channel>。"""
    token = admin_key.strip()
    match = re.match(r"^(sk-[a-zA-Z0-9]+)(-\d+)?$", token)
    if match:
        base = match.group(1)
    else:
        parts = token.split("-")
        if len(parts) > 1 and parts[-1].isdigit():
            base = "-".join(parts[:-1])
        else:
            base = token
    return f"{base}-{channel_id}"


# --------------------------------------------------------------------------- HTTP
def _http(url: str, headers: Dict[str, str], data: Optional[bytes] = None,
          timeout: float = 20.0) -> Tuple[int, Dict[str, str], bytes]:
    req = urllib.request.Request(url, data=data, headers=headers,
                                 method="POST" if data is not None else "GET")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.getcode(), {k.lower(): v for k, v in resp.getheaders()}, resp.read()
    except urllib.error.HTTPError as exc:
        body = b""
        try:
            body = exc.read()
        except Exception:
            pass
        return exc.code, {k.lower(): v for k, v in (exc.headers or {}).items()}, body
    except Exception as exc:  # 网络异常统一折算为 0
        return 0, {}, str(exc).encode("utf-8", "replace")


def fetch_channel_detail(base_url: str, pat: str, channel_id: int,
                         timeout: float = 20.0) -> Tuple[bool, Dict[str, Any], str]:
    status, _, body = _http(f"{base_url.rstrip('/')}/api/channel/{channel_id}",
                            {"Authorization": f"Bearer {pat}", "Content-Type": "application/json"},
                            timeout=timeout)
    if status != 200:
        return False, {}, f"渠道详情接口 HTTP {status}: {body[:200].decode('utf-8', 'replace')}"
    try:
        payload = json.loads(body.decode("utf-8"))
    except Exception as exc:
        return False, {}, f"渠道详情响应非 JSON: {exc}"
    if not payload.get("success"):
        return False, {}, f"渠道详情获取失败: {payload.get('message', '未知错误')}"
    return True, payload.get("data") or {}, "ok"


def chat_once(base_url: str, pinned_key: str, model: str, timeout: float) -> Dict[str, Any]:
    """定渠道 1-token 探活，返回状态码 / 请求 ID / 内容样本。"""
    body = json.dumps({
        "model": model,
        "messages": [{"role": "user", "content": "ping"}],
        "max_tokens": 1,
        "stream": False,
    }).encode("utf-8")
    started = time.time()
    status, headers, raw = _http(f"{base_url.rstrip('/')}/v1/chat/completions",
                                 {"Authorization": f"Bearer {pinned_key}",
                                  "Content-Type": "application/json"},
                                 data=body, timeout=timeout)
    elapsed = round(time.time() - started, 3)
    text = raw.decode("utf-8", "replace")
    content, returned_model, usage = "", "", {}
    if status == 200:
        try:
            payload = json.loads(text)
            returned_model = payload.get("model", "")
            usage = payload.get("usage") or {}
            choices = payload.get("choices") or []
            if choices:
                message = choices[0].get("message") or {}
                content = message.get("content") or message.get("reasoning_content") or ""
        except Exception:
            pass
    return {
        "status": status,
        "elapsed": elapsed,
        "request_id": headers.get("x-oneapi-request-id", ""),
        "model_returned": returned_model,
        "usage": usage,
        "sample": content[:60],
        "error_body": "" if status == 200 else text[:300],
    }


def lookup_log_by_request_id(base_url: str, pat: str, request_id: str,
                             retries: int = 10, interval: float = 3.0) -> Dict[str, Any]:
    """按 request_id 回查日志，用于闭环核验定渠道是否真实命中。"""
    if not request_id:
        return {"found": False, "reason": "响应未返回 X-Oneapi-Request-Id"}
    url = (f"{base_url.rstrip('/')}/api/log/?p=0&page_size=1"
           f"&request_id={urllib.request.quote(request_id)}")
    last = "未查询到日志"
    for attempt in range(1, retries + 1):
        status, _, body = _http(url, {"Authorization": f"Bearer {pat}"}, timeout=20.0)
        if status != 200:
            last = f"日志接口 HTTP {status}"
        else:
            try:
                payload = json.loads(body.decode("utf-8"))
                items = ((payload.get("data") or {}).get("items") or [])
                if items:
                    item = items[0]
                    other_raw = item.get("other") or "{}"
                    use_channel: List[str] = []
                    try:
                        other = json.loads(other_raw) if isinstance(other_raw, str) else (other_raw or {})
                        use_channel = list(((other.get("admin_info") or {}).get("use_channel") or []))
                    except Exception:
                        pass
                    return {
                        "found": True,
                        "channel": item.get("channel"),
                        "channel_name": item.get("channel_name", ""),
                        "model": item.get("model_name", ""),
                        "use_channel": use_channel,
                        "token_name": item.get("token_name", ""),
                        "upstream_request_id": item.get("upstream_request_id", ""),
                    }
                last = "日志尚未落库"
            except Exception as exc:
                last = f"日志响应解析失败: {exc}"
        if attempt < retries:
            time.sleep(interval)
    return {"found": False, "reason": last}


# --------------------------------------------------------------------------- 结果模型
@dataclass
class LayerResult:
    layer: str
    status: str            # PASS / FAIL / WARN / SKIP
    detail: str = ""
    metrics: Dict[str, Any] = field(default_factory=dict)


@dataclass
class ChannelReport:
    channel_id: int
    channel_name: str = ""
    base_url: str = ""
    model: str = ""
    pinned_key_tail: str = ""
    layers: List[LayerResult] = field(default_factory=list)
    total_cases: int = 0
    passed_cases: int = 0
    failed_cases: int = 0
    pass_rate: float = 0.0
    duration: float = 0.0
    verdict: str = "FAIL"

    def add(self, layer: LayerResult) -> None:
        self.layers.append(layer)


# --------------------------------------------------------------------------- 测试层
# --------------------------------------------------------------------------- 模型名匹配
# 预检的「渠道号 ↔ 模型名是否对得上」不写死判定规则，而是由配置驱动：
#   注册表 defaults.model_match / 目标级 model_match / CLI --model-match 三级覆盖。
# 支持的模式（mode）：exact / iexact / normalized / contains / fuzzy / any

MODEL_MATCH_MODES = ("exact", "iexact", "normalized", "contains", "fuzzy", "any")
DEFAULT_MODEL_MATCH = {"mode": "exact", "min_score": 0.85}


def normalize_model_name(name: str) -> str:
    """归一化模型名：小写，并把 `_` `.` 统一成 `-`，供 normalized 模式比对。

    例：deepseek-v4.1-flash -> deepseek-v4-1-flash
    """
    return re.sub(r"[._]", "-", str(name or "").strip().lower())


def build_model_candidates(detail: Dict[str, Any]) -> Dict[str, List[str]]:
    """从渠道元数据里提取所有可接受的模型名。

    NewAPI 渠道有两个字段会声明模型：
      - `models`        ：对外声明的模型名列表（逗号分隔）
      - `model_mapping` ：{对外名: 上游真实名} 的重写映射，对外名同样可被接受
    只读 `models` 会漏掉「仅靠 mapping 声明」的模型，是最常见的误判来源。
    """
    raw_models = str(detail.get("models") or "")
    declared = [m.strip() for m in raw_models.split(",") if m.strip()]
    mapping_keys: List[str] = []
    mapping_values: List[str] = []
    raw_mapping = detail.get("model_mapping")
    if raw_mapping:
        try:
            mapping = json.loads(raw_mapping) if isinstance(raw_mapping, str) else dict(raw_mapping)
            if isinstance(mapping, dict):
                mapping_keys = [str(k).strip() for k in mapping if str(k).strip()]
                mapping_values = [str(v).strip() for v in mapping.values() if str(v).strip()]
        except Exception:
            pass
    return {
        "declared": declared,
        "mapping_keys": mapping_keys,
        "mapping_values": mapping_values,
        # 请求时应当使用的对外名：先 models，再 mapping 的键
        "accepted": declared + [k for k in mapping_keys if k not in declared],
    }


def match_model(hint: str, candidates: Dict[str, List[str]],
                mode: str = "exact", min_score: float = 0.85) -> Dict[str, Any]:
    """按配置的模式判断模型名是否属于渠道，返回判定明细。"""
    import difflib

    accepted = candidates.get("accepted") or []
    hint = str(hint or "").strip()
    result: Dict[str, Any] = {
        "hint": hint, "mode": mode, "matched": False,
        "resolved": "", "strategy": "", "suggestions": [], "accepted": accepted,
    }
    if not hint:
        result["strategy"] = "留空未指定"
        result["matched"] = True
        return result
    if not accepted:
        result["strategy"] = "渠道未声明任何模型"
        return result

    if mode == "any":
        result.update(matched=True, resolved=hint, strategy="any：不校验模型名")
        return result

    if mode in ("exact", "iexact"):
        pool = accepted if mode == "exact" else [a.lower() for a in accepted]
        target = hint if mode == "exact" else hint.lower()
        for original, cmp_val in zip(accepted, pool):
            if cmp_val == target:
                result.update(matched=True, resolved=original, strategy=mode)
                return result

    elif mode == "normalized":
        norm_hint = normalize_model_name(hint)
        for original in accepted:
            if normalize_model_name(original) == norm_hint:
                result.update(matched=True, resolved=original, strategy="normalized")
                return result

    elif mode == "contains":
        low_hint = hint.lower()
        for original in accepted:
            low = original.lower()
            if low_hint in low or low in low_hint:
                result.update(matched=True, resolved=original, strategy="contains")
                return result

    elif mode == "fuzzy":
        best, best_score = "", 0.0
        for original in accepted:
            score = difflib.SequenceMatcher(None, hint.lower(), original.lower()).ratio()
            if score > best_score:
                best, best_score = original, score
        result["score"] = round(best_score, 4)
        if best_score >= float(min_score):
            result.update(matched=True, resolved=best, strategy=f"fuzzy({best_score:.2f})")
            return result
        result["suggestions"] = [best] if best else []

    # 未命中：给出最接近的候选，便于用户直接改正
    if not result["suggestions"]:
        scored = sorted(
            accepted,
            key=lambda a: difflib.SequenceMatcher(None, hint.lower(), a.lower()).ratio(),
            reverse=True,
        )
        result["suggestions"] = scored[:3]
    result["strategy"] = f"{mode} 未命中"
    return result


def resolve_model_match_config(registry: Dict[str, Any], target: Optional[Dict[str, Any]],
                               cli_mode: str = "", cli_min_score: Optional[float] = None
                               ) -> Dict[str, Any]:
    """三级覆盖：CLI > 目标级 > 注册表 defaults > 内置默认。"""
    cfg = dict(DEFAULT_MODEL_MATCH)
    for source in ((registry.get("defaults") or {}).get("model_match"),
                   (target or {}).get("model_match")):
        if isinstance(source, dict):
            cfg.update({k: v for k, v in source.items() if v not in (None, "")})
        elif isinstance(source, str) and source.strip():
            cfg["mode"] = source.strip()
    if cli_mode:
        cfg["mode"] = cli_mode
    if cli_min_score is not None:
        cfg["min_score"] = cli_min_score
    mode = str(cfg.get("mode") or "exact").strip().lower()
    if mode not in MODEL_MATCH_MODES:
        raise ValueError(f"未知的模型匹配模式 [{mode}]；可选: {', '.join(MODEL_MATCH_MODES)}")
    cfg["mode"] = mode
    try:
        cfg["min_score"] = float(cfg.get("min_score", 0.85))
    except (TypeError, ValueError):
        cfg["min_score"] = 0.85
    return cfg


def layer_precheck(report: ChannelReport, pat: str, base_url: str,
                   model_hint: str, timeout: float,
                   match_cfg: Optional[Dict[str, Any]] = None) -> bool:
    ok, detail, message = fetch_channel_detail(base_url, pat, report.channel_id, timeout)
    if not ok:
        report.add(LayerResult("L0 渠道元数据预检", "FAIL", message))
        return False
    name = str(detail.get("name", f"channel_{report.channel_id}"))
    status_val = detail.get("status", 1)
    candidates = build_model_candidates(detail)
    accepted = candidates["accepted"]
    report.channel_name = name
    if status_val != 1:
        report.add(LayerResult("L0 渠道元数据预检", "FAIL",
                               f"渠道 [{report.channel_id}] {name} 处于禁用状态 (status={status_val})",
                               {"models": accepted}))
        return False

    cfg = match_cfg or dict(DEFAULT_MODEL_MATCH)
    verdict = match_model(model_hint, candidates, cfg.get("mode", "exact"),
                          cfg.get("min_score", 0.85))
    metrics = {
        "models": accepted,
        "declared": candidates["declared"],
        "mapping_keys": candidates["mapping_keys"],
        "status": status_val,
        "match": verdict,
    }

    if not verdict["matched"]:
        tip = "、".join(verdict["suggestions"]) if verdict["suggestions"] else "无"
        reason = f"模型 [{model_hint}] 与渠道 {report.channel_id} 不匹配"
        if verdict["strategy"] == "渠道未声明任何模型":
            reason = f"渠道 {report.channel_id} 未声明任何模型，无法校验 [{model_hint}]"
        report.add(LayerResult(
            "L0 渠道元数据预检", "FAIL",
            f"{reason}（匹配模式={cfg.get('mode')}）；该渠道支持: "
            f"{', '.join(accepted) or '(空)'}；最接近: {tip}", metrics))
        return False

    if model_hint:
        report.model = str(verdict["resolved"] or model_hint)
    else:
        report.model = accepted[0] if accepted else ""
    note = f"模型 {report.model}"
    if verdict["resolved"] and model_hint and verdict["resolved"] != model_hint:
        note = f"模型 {report.model}（由 [{model_hint}] 匹配，模式={verdict['strategy']}）"
    elif model_hint:
        note = f"模型 {report.model}（匹配模式={cfg.get('mode')}）"
    report.add(LayerResult("L0 渠道元数据预检", "PASS",
                           f"渠道 {report.channel_id} [{name}] 启用，{note}", metrics))
    return True


def layer_smoke(report: ChannelReport, pinned_key: str, base_url: str,
                timeout: float) -> Dict[str, Any]:
    result = chat_once(base_url, pinned_key, report.model, timeout)
    if result["status"] == 200:
        report.add(LayerResult("L1 定渠道冒烟探活", "PASS",
                               f"HTTP 200，{result['elapsed']}s，request_id={result['request_id']}",
                               result))
    else:
        report.add(LayerResult("L1 定渠道冒烟探活", "FAIL",
                               f"HTTP {result['status']}：{result['error_body']}", result))
    return result


def layer_compat(report: ChannelReport, pinned_key: str, base_url: str,
                 timeout: float, out_dir: Path, min_pass_rate: float,
                 cases: Optional[List[str]] = None) -> None:
    if not PROBE_SCRIPT.exists():
        report.add(LayerResult("L2 协议兼容矩阵", "SKIP", f"探针脚本不存在: {PROBE_SCRIPT}"))
        return
    case_dir = out_dir / "compat"
    case_dir.mkdir(parents=True, exist_ok=True)
    # 清掉上一次残留的 report.json：探针在用例号非法时不会重写，残留文件会伪造“全部通过”
    report_path = case_dir / "report.json"
    if report_path.exists():
        try:
            report_path.unlink()
        except OSError:
            pass
    cmd = [sys.executable, str(PROBE_SCRIPT),
           "--url", f"{base_url.rstrip('/')}/v1",
           "--key", pinned_key,
           "--model", report.model,
           "--timeout", str(int(timeout)),
           "--out", str(case_dir)]
    # 指定用例号：只跑选中用例，全部命中才计入通过率分母
    if cases:
        for case_id in cases:
            cmd.extend(["--case", case_id])
    started = time.time()
    try:
        proc = subprocess.run(cmd, cwd=str(ROOT_DIR), capture_output=True, text=True,
                              timeout=timeout * 3)
        elapsed = round(time.time() - started, 2)
    except subprocess.TimeoutExpired:
        report.add(LayerResult("L2 协议兼容矩阵", "FAIL", f"执行超时 (>{int(timeout * 3)}s)"))
        return
    except Exception as exc:
        report.add(LayerResult("L2 协议兼容矩阵", "FAIL", f"执行异常: {exc}"))
        return

    report_path = case_dir / "report.json"
    total = passed = failed = 0
    failures: List[Dict[str, str]] = []
    # 探针在用例号非法时以 parser.error 退出(2)，既不写 report.json 也不打 API，
    # 必须在这里显式识别，否则会退化成「0 例通过率即通过」的假阳性。
    if proc.returncode != 0 and not report_path.exists():
        err_tail = (proc.stderr or proc.stdout or "").strip().splitlines()
        reason = err_tail[-1] if err_tail else f"退出码 {proc.returncode}"
        report.add(LayerResult("L2 协议兼容矩阵", "FAIL",
                               f"探针执行失败（未生成报告）：{reason[:300]}",
                               {"exit_code": proc.returncode, "cases": cases or []}))
        return

    if report_path.exists():
        try:
            payload = json.loads(report_path.read_text(encoding="utf-8"))
            summary = payload.get("summary") or {}
            total = int(summary.get("calls", summary.get("cases", 0)) or 0)
            passed = int(summary.get("passed", 0) or 0)
            failed = int(summary.get("failed", 0) or 0)
            for item in payload.get("results", []):
                if item.get("status") == "failed":
                    failures.append({
                        "case_id": str(item.get("case_id", "")),
                        "issues": "; ".join(item.get("issues") or [])[:300],
                    })
        except Exception as exc:
            report.add(LayerResult("L2 协议兼容矩阵", "FAIL", f"report.json 解析失败: {exc}"))
            return
    else:
        report.add(LayerResult("L2 协议兼容矩阵", "FAIL",
                               f"未生成 report.json，退出码 {proc.returncode}，"
                               f"stderr: {(proc.stderr or '')[:300]}"))
        return

    report.total_cases = total
    report.passed_cases = passed
    report.failed_cases = failed
    report.pass_rate = round(passed / total * 100, 2) if total else 0.0

    scope = f"选中 {len(cases)} 例" if cases else "全量 30 例"
    # 用例号与实际执行数不符时视为探针未按预期筛选，直接判 FAIL 防止误放行
    if cases and total and total != len(cases):
        report.add(LayerResult("L2 协议兼容矩阵", "FAIL",
                               f"用例数不符：指定 {len(cases)} 例（{', '.join(cases)}）"
                               f"但实际执行 {total} 例，疑似筛选失效",
                               {"cases": cases, "executed": total}))
        return

    # 门禁按「通过率是否达到阈值」判定，而非「是否存在单例失败」：
    # 个别用例（如 tokens.feedback.long_tool）失败可能源于模型自身输出长度策略，
    # 属于模型行为而非渠道/传输故障，不应单独否决整条渠道。
    if total == 0:
        status = "FAIL"
        detail = f"未采集到任何用例结果（退出码 {proc.returncode}），无法评估通过率"
    else:
        meets_gate = report.pass_rate >= min_pass_rate
        status = "PASS" if meets_gate else "FAIL"
        verdict_hint = "达到" if meets_gate else "低于"
        detail = (f"[{scope}] {passed}/{total} 通过，{failed} 失败，通过率 {report.pass_rate}% "
                  f"{verdict_hint}门禁 {min_pass_rate}%，耗时 {elapsed}s")
    report.add(LayerResult("L2 协议兼容矩阵", status, detail,
                           {"failures": failures[:10], "exit_code": proc.returncode,
                            "pass_rate": report.pass_rate, "min_pass_rate": min_pass_rate,
                            "cases": cases or []}))


def layer_verify(report: ChannelReport, pat: str, base_url: str,
                 smoke: Dict[str, Any]) -> None:
    request_id = smoke.get("request_id") or ""
    log = lookup_log_by_request_id(base_url, pat, request_id)
    if not log.get("found"):
        report.add(LayerResult("L3 定渠道日志闭环", "WARN",
                               f"未能按 request_id 回查日志: {log.get('reason')}；"
                               f"请求本身已成功，闭环判定降级为待确认",
                               {"request_id": request_id}))
        return
    hit_channel = log.get("channel")
    use_channel = log.get("use_channel") or []
    matched = (hit_channel == report.channel_id) or (str(report.channel_id) in use_channel)
    if matched:
        report.add(LayerResult("L3 定渠道日志闭环", "PASS",
                               f"日志渠道={hit_channel} [{log.get('channel_name')}]，"
                               f"use_channel={use_channel}，确认命中目标渠道",
                               log))
    else:
        report.add(LayerResult("L3 定渠道日志闭环", "FAIL",
                               f"日志渠道={hit_channel}，use_channel={use_channel}，"
                               f"与目标渠道 {report.channel_id} 不一致（疑似被轮询改写）",
                               log))


# --------------------------------------------------------------------------- 报告
def build_markdown(reports: List[ChannelReport], min_pass_rate: float) -> str:
    lines = ["# 🎯 主站定渠道测试报告 (Pinned-Channel Suite)\n"]
    lines.append(f"> **生成时间**: {time.strftime('%Y-%m-%d %H:%M:%S')}  ")
    lines.append(f"> **定渠道机制**: 管理员 Key + `-<渠道号>` 后缀 (NewAPI Token Pin)  ")
    lines.append(f"> **门禁阈值**: 用例通过率 ≥ {min_pass_rate}%\n")
    lines.append("| 渠道号 | 渠道名称 | 模型 | 判定 | 通过率 | 耗时 |")
    lines.append("|---|---|---|---|---|---|")
    for rep in reports:
        badge = "🟢 PASS" if rep.verdict == "PASS" else "🔴 FAIL"
        lines.append(f"| {rep.channel_id} | {rep.channel_name} | `{rep.model}` | {badge} | "
                     f"{rep.pass_rate}% ({rep.passed_cases}/{rep.total_cases}) | {rep.duration}s |")
    for rep in reports:
        lines.append(f"\n## 渠道 {rep.channel_id} · {rep.channel_name}\n")
        lines.append("| 层级 | 结论 | 说明 |")
        lines.append("|---|---|---|")
        for layer in rep.layers:
            lines.append(f"| {layer.layer} | {layer.status} | {layer.detail} |")
    return "\n".join(lines)


def build_html(reports: List[ChannelReport], min_pass_rate: float) -> str:
    rows = []
    for rep in reports:
        badge_cls = "badge-ok" if rep.verdict == "PASS" else "badge-fail"
        layer_rows = "".join(
            f"<tr><td>{html.escape(l.layer)}</td>"
            f"<td class=\"st st-{l.status.lower()}\">{l.status}</td>"
            f"<td>{html.escape(l.detail)}</td></tr>"
            for l in rep.layers
        )
        rows.append(f"""
        <section class="card">
          <h3>渠道 {rep.channel_id} · {html.escape(rep.channel_name)} <span class="badge {badge_cls}">{rep.verdict}</span></h3>
          <p class="meta">模型 <code>{html.escape(rep.model)}</code> ｜ 通过率 {rep.pass_rate}%
             ({rep.passed_cases}/{rep.total_cases}) ｜ 耗时 {rep.duration}s ｜ 网关 {html.escape(rep.base_url)}</p>
          <table><thead><tr><th style="width:190px">层级</th><th style="width:80px">结论</th><th>说明</th></tr></thead>
          <tbody>{layer_rows}</tbody></table>
        </section>""")
    return f"""<!DOCTYPE html>
<html lang="zh-CN"><head><meta charset="UTF-8">
<title>主站定渠道测试报告</title>
<style>
 body{{font-family:-apple-system,"Segoe UI","Microsoft YaHei",sans-serif;background:#f6f8fb;color:#1e293b;padding:24px;}}
 .wrap{{max-width:1080px;margin:0 auto;}}
 h1{{font-size:22px;margin:0 0 6px;}}
 .sub{{color:#64748b;font-size:13px;margin-bottom:20px;}}
 .card{{background:#fff;border:1px solid #e2e8f0;border-radius:10px;padding:18px 20px;margin-bottom:16px;}}
 .card h3{{margin:0 0 8px;font-size:16px;}}
 .meta{{color:#64748b;font-size:13px;margin:0 0 12px;}}
 table{{width:100%;border-collapse:collapse;font-size:13px;}}
 th,td{{padding:9px 12px;border-bottom:1px solid #eef2f7;text-align:left;vertical-align:top;}}
 th{{background:#f1f5f9;font-weight:600;}}
 .badge{{padding:2px 8px;border-radius:4px;font-size:12px;font-weight:600;}}
 .badge-ok{{background:#dcfce7;color:#15803d;}}
 .badge-fail{{background:#fee2e2;color:#b91c1c;}}
 .st{{font-weight:600;}}
 .st-pass{{color:#15803d;}} .st-fail{{color:#b91c1c;}}
 .st-warn{{color:#b45309;}} .st-skip{{color:#64748b;}}
 code{{background:#f1f5f9;padding:1px 5px;border-radius:4px;}}
</style></head><body><div class="wrap">
<h1>🎯 主站定渠道测试报告</h1>
<div class="sub">生成时间 {time.strftime('%Y-%m-%d %H:%M:%S')} ｜
 定渠道机制：管理员 Key + <code>-&lt;渠道号&gt;</code> ｜ 门禁阈值 {min_pass_rate}%</div>
{''.join(rows)}
</div></body></html>
"""


# --------------------------------------------------------------------------- 目标注册表
TARGETS_FILE = ROOT_DIR / "pin_targets.json"
TARGETS_EXAMPLE_FILE = ROOT_DIR / "pin_targets.example.json"


def load_targets(path: Optional[str] = None) -> Dict[str, Any]:
    """加载目标注册表。优先 pin_targets.json，缺失时回退模板。"""
    candidates = [Path(path)] if path else [TARGETS_FILE, TARGETS_EXAMPLE_FILE]
    for candidate in candidates:
        if candidate.exists():
            try:
                payload = json.loads(candidate.read_text(encoding="utf-8"))
            except Exception as exc:
                raise ValueError(f"目标注册表解析失败 ({candidate}): {exc}")
            payload["_source"] = str(candidate)
            return payload
    return {"_source": "", "defaults": {}, "targets": []}


def list_targets(payload: Dict[str, Any]) -> None:
    defaults = payload.get("defaults") or {}
    default_match = defaults.get("model_match") or {}
    default_mode = (default_match.get("mode") if isinstance(default_match, dict)
                    else default_match) or DEFAULT_MODEL_MATCH["mode"]
    print(f"📋 目标注册表: {payload.get('_source') or '(未找到)'}")
    print(f"   默认网关 : {defaults.get('base_url', DEFAULT_BASE_URL)}")
    print(f"   默认策略 : {defaults.get('strategy', 'full')}")
    print(f"   默认门禁 : {defaults.get('min_pass_rate', 90.0)}%")
    print(f"   默认匹配 : {default_mode}\n")
    targets = payload.get("targets") or []
    if not targets:
        print("  (空)")
        return
    print(f"{'名称':<28}{'渠道号':<10}{'模型':<24}{'用例':<12}{'匹配':<12}")
    print("-" * 92)
    for item in targets:
        cases = item.get("cases") or []
        case_hint = f"{len(cases)} 例" if cases else "全部 30 例"
        item_match = item.get("model_match") or {}
        mode = (item_match.get("mode") if isinstance(item_match, dict) else item_match) or default_mode
        print(f"{str(item.get('name', '-')):<28}{str(item.get('channel', '-')):<10}"
              f"{str(item.get('model') or '(自动)'):<24}{case_hint:<12}{str(mode):<12}")


def resolve_target(payload: Dict[str, Any], name: str) -> Dict[str, Any]:
    for item in payload.get("targets") or []:
        if str(item.get("name", "")).strip() == name.strip():
            return item
    known = ", ".join(str(t.get("name")) for t in (payload.get("targets") or [])) or "(空)"
    raise ValueError(f"注册表中找不到目标 [{name}]；已有: {known}")


def parse_case_list(raw: str) -> List[str]:
    """用例号列表，支持逗号分隔；空串表示全部用例。"""
    result: List[str] = []
    for token in str(raw or "").replace(";", ",").split(","):
        token = token.strip()
        if token and token not in result:
            result.append(token)
    return result


# --------------------------------------------------------------------------- 主流程
def resolve_channels(raw: str) -> List[int]:
    channels: List[int] = []
    for token in str(raw or "").replace(";", ",").split(","):
        token = token.strip()
        if not token:
            continue
        if not token.isdigit():
            raise ValueError(f"渠道号必须为纯数字: {token}")
        value = int(token)
        if value not in channels:
            channels.append(value)
    return channels


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="主站定渠道测试套件（管理员 PAT + 渠道号；令牌/模型/渠道/用例全部占位化）",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
示例：
  # 1) 临时跑一个渠道（最常用：只报渠道号+模型名+用例号）
  python3 pin_channel_suite.py -c 391 -m kimi-k3.1-pro --cases control.json,tokens.maxtok1

  # 2) 按注册表里预置的目标跑（目标名对应用 pin_targets.json 的 name）
  python3 pin_channel_suite.py --target shuyan-k3-pro-391

  # 3) 看有哪些预置目标
  python3 pin_channel_suite.py --list-targets

  # 4) 看探针支持哪些用例号
  python3 compatibility_suite/api_compat_probe.py --list-cases
""")
    parser.add_argument("--channel", "-c", default=os.getenv("TARGET_CHANNEL_ID")
                        or os.getenv("CHANNEL_ID") or "",
                        help="目标渠道号，支持逗号分隔多个；也可用 TARGET_CHANNEL_ID")
    parser.add_argument("--model", "-m", default=os.getenv("MODEL_NAME") or "",
                        help="模型名，留空则取渠道支持的第一个模型")
    parser.add_argument("--cases", default=os.getenv("TEST_CASES") or "",
                        help="用例号，逗号分隔（如 control.json,tokens.maxtok1）；留空跑全部 30 例")
    parser.add_argument("--target", "-t", default="",
                        help="按 pin_targets.json 中预置的目标名执行（可替代 -c/-m/--cases）")
    parser.add_argument("--targets-file", default="", help="自定义目标注册表路径")
    parser.add_argument("--list-targets", action="store_true", help="列出注册表中的预置目标")
    parser.add_argument("--base-url", "-u", default=os.getenv("GATEWAY_URL") or DEFAULT_BASE_URL,
                        help=f"主站网关地址，默认 {DEFAULT_BASE_URL}")
    parser.add_argument("--strategy", default=os.getenv("STRATEGY") or "full",
                        choices=["smoke", "compat", "full"],
                        help="smoke=仅 L0/L1；compat=L0~L2；full=L0~L3(含日志闭环)")
    parser.add_argument("--min-pass-rate", type=float,
                        default=float(os.getenv("MIN_PASS_RATE") or 90.0),
                        help="用例通过率门禁，默认 90.0")
    parser.add_argument("--timeout", type=float,
                        default=float(os.getenv("TEST_TIMEOUT") or DEFAULT_TIMEOUT),
                        help="单请求超时秒数，默认 180")
    parser.add_argument("--pat", default="", help="管理员 PAT（优先于环境变量，仅调试用，勿写入脚本）")
    parser.add_argument("--admin-key", default="", help="管理员 SK Key（优先于环境变量，仅调试用）")
    parser.add_argument("--out-dir", default=str(REPORTS_DIR), help="报告输出目录")
    parser.add_argument("--model-match", default=os.getenv("MODEL_MATCH") or "",
                        choices=[""] + list(MODEL_MATCH_MODES),
                        help="渠道与模型名匹配模式：exact(默认)/iexact/normalized/contains/fuzzy/any；"
                             "也可在注册表 defaults.model_match 配置，CLI 优先级最高")
    parser.add_argument("--model-min-score", type=float,
                        default=(float(os.environ["MODEL_MATCH_MIN_SCORE"])
                                 if os.getenv("MODEL_MATCH_MIN_SCORE") else None),
                        help="fuzzy 模式的相似度阈值，默认 0.85")
    parser.add_argument("--precheck-only", action="store_true",
                        help="只做 L0 预检（校验渠道号与模型名是否对得上），不发起推理请求")
    parser.add_argument("--skip-verify", action="store_true", help="跳过 L3 日志闭环核验")
    parser.add_argument("--dry-run", action="store_true", help="仅打印将执行的动作")
    return parser.parse_args()


def main() -> int:
    args = parse_args()

    # ---- 目标注册表：--list-targets 只列举不执行
    try:
        registry = load_targets(args.targets_file or None)
    except ValueError as exc:
        print(f"[ERROR] {exc}", file=sys.stderr)
        return EXIT_PRECONDITION
    if args.list_targets:
        list_targets(registry)
        return EXIT_OK

    # ---- 目标解析：--target 覆盖 -c/-m/--cases
    defaults = registry.get("defaults") or {}
    chosen_target: Optional[Dict[str, Any]] = None
    if args.target:
        try:
            chosen = resolve_target(registry, args.target)
        except ValueError as exc:
            print(f"[ERROR] {exc}", file=sys.stderr)
            return EXIT_NO_CHANNEL
        chosen_target = chosen
        args.channel = str(chosen.get("channel", ""))
        args.model = str(chosen.get("model") or "")
        if not args.cases:
            args.cases = ",".join(chosen.get("cases") or [])
        args.base_url = args.base_url or str(defaults.get("base_url") or DEFAULT_BASE_URL)
        print(f"[INFO] 已加载预置目标 [{args.target}]：渠道 {args.channel}，"
              f"模型 {args.model or '(自动)'}")

    # 兜底：单体参数缺省时从注册表 defaults 取值
    if not args.base_url:
        args.base_url = str(defaults.get("base_url") or DEFAULT_BASE_URL)

    case_ids = parse_case_list(args.cases)

    # 模型匹配策略：CLI > 目标级 > 注册表 defaults > 内置默认
    try:
        match_cfg = resolve_model_match_config(registry, chosen_target,
                                               args.model_match, args.model_min_score)
    except ValueError as exc:
        print(f"[ERROR] {exc}", file=sys.stderr)
        return EXIT_PRECONDITION

    if not str(args.channel).strip():
        print("[ERROR] 缺少目标渠道号：请通过 --channel / TARGET_CHANNEL_ID / --target 指定。",
              file=sys.stderr)
        return EXIT_NO_CHANNEL

    try:
        channel_ids = resolve_channels(args.channel)
    except ValueError as exc:
        print(f"[ERROR] {exc}", file=sys.stderr)
        return EXIT_NO_CHANNEL
    if not channel_ids:
        print("[ERROR] 渠道号列表为空。", file=sys.stderr)
        return EXIT_NO_CHANNEL

    pat = get_pat()
    admin_key = get_admin_key()

    print("=" * 72)
    print("🎯 主站定渠道测试套件 (Pinned-Channel Suite)")
    print(f"🌐 网关地址 : {args.base_url}")
    print(f"📌 目标渠道 : {', '.join(str(c) for c in channel_ids)}")
    print(f"🧠 模型     : {args.model or '(自动取渠道首个模型)'}")
    print(f"🧪 用例     : {', '.join(case_ids) if case_ids else '全部 30 例'}")
    print(f"⏱️ 策略     : {args.strategy} | 门禁 {args.min_pass_rate}% | 超时 {args.timeout}s")
    print(f"🔍 模型匹配 : {match_cfg['mode']}"
          + (f" (阈值 {match_cfg['min_score']})" if match_cfg["mode"] == "fuzzy" else ""))
    print(f"🔑 PAT      : {'已注入' if pat else '缺失'}"
          f" | 管理员 SK : {'已注入' if admin_key else '缺失'}")
    print("=" * 72)

    if args.dry_run:
        print("[DRY-RUN] 校验通过，未执行实际请求。")
        return EXIT_OK

    if not pat:
        print("[ERROR] 缺少管理员 PAT：请设置环境变量 NEWAPI_ADMIN_ACCESS_TOKEN（或 --pat）。",
              file=sys.stderr)
        return EXIT_PRECONDITION
    # 仅预检模式不发起推理，无需管理员 SK Key
    if not args.precheck_only:
        if not admin_key:
            print("[ERROR] 缺少管理员 SK Key：请设置环境变量 NEWAPI_ADMIN_KEY（形如 sk-xxxx）。\n"
                  "        说明：PAT 只能访问 /api/* 管理接口，无法直接用于 /v1/* 推理与渠道钉住。",
                  file=sys.stderr)
            return EXIT_PRECONDITION
        if not str(admin_key).startswith("sk-"):
            print("[ERROR] 管理员 SK Key 必须以 sk- 开头，否则无法拼接渠道钉住后缀。", file=sys.stderr)
            return EXIT_PRECONDITION

    out_root = Path(args.out_dir)
    out_root.mkdir(parents=True, exist_ok=True)

    reports: List[ChannelReport] = []
    exit_code = EXIT_OK

    for channel_id in channel_ids:
        started = time.time()
        report = ChannelReport(channel_id=channel_id, base_url=args.base_url,
                               model=args.model)
        pinned_key = build_pinned_key(admin_key, channel_id) if admin_key else ""
        report.pinned_key_tail = f"sk-***-{channel_id}"
        cell_dir = out_root / f"_work_{channel_id}"
        cell_dir.mkdir(parents=True, exist_ok=True)

        # L0 预检（渠道号 ↔ 模型名是否对得上）
        if not layer_precheck(report, pat, args.base_url, args.model, args.timeout, match_cfg):
            report.verdict = "FAIL"
            report.duration = round(time.time() - started, 2)
            reports.append(report)
            last_detail = report.layers[-1].detail
            if "禁用" in last_detail:
                exit_code = EXIT_CHANNEL_DISABLED
            elif "不匹配" in last_detail or "未声明任何模型" in last_detail:
                exit_code = EXIT_MODEL_MISMATCH
            else:
                exit_code = EXIT_PRECONDITION
            continue

        # 仅预检模式：L0 通过即结束
        if args.precheck_only:
            report.verdict = "PASS"
            report.duration = round(time.time() - started, 2)
            reports.append(report)
            continue

        # L1 冒烟
        smoke = layer_smoke(report, pinned_key, args.base_url, args.timeout)
        if smoke["status"] != 200:
            report.verdict = "FAIL"
            report.duration = round(time.time() - started, 2)
            reports.append(report)
            exit_code = EXIT_SMOKE_FAIL
            continue

        # L2 兼容
        if args.strategy in ("compat", "full"):
            layer_compat(report, pinned_key, args.base_url, args.timeout, cell_dir,
                         args.min_pass_rate, case_ids)

        # L3 闭环
        if args.strategy == "full" and not args.skip_verify:
            layer_verify(report, pat, args.base_url, smoke)

        report.duration = round(time.time() - started, 2)
        gate_ok = True
        for layer in report.layers:
            if layer.status == "FAIL":
                gate_ok = False
        if report.total_cases and report.pass_rate < args.min_pass_rate:
            gate_ok = False
        report.verdict = "PASS" if gate_ok else "FAIL"
        if not gate_ok and exit_code == EXIT_OK:
            exit_code = EXIT_GATE_FAIL
        reports.append(report)

    suffix = "定渠道测试"
    stem = f"{'_'.join(str(r.channel_id) for r in reports)}_{suffix}"
    md_text = build_markdown(reports, args.min_pass_rate)
    html_text = build_html(reports, args.min_pass_rate)
    json_text = json.dumps([asdict(r) for r in reports], ensure_ascii=False, indent=2)

    (out_root / f"{stem}.md").write_text(md_text, encoding="utf-8")
    (out_root / f"{stem}.html").write_text(html_text, encoding="utf-8")
    (out_root / f"{stem}.json").write_text(json_text, encoding="utf-8")

    print("\n" + md_text)
    print("\n✅ 报告已生成：")
    print(f"   - {out_root / (stem + '.html')}")
    print(f"   - {out_root / (stem + '.md')}")
    print(f"   - {out_root / (stem + '.json')}")
    print(f"\n整体判定: {'PASS' if exit_code == EXIT_OK else 'FAIL'} (exit={exit_code})")
    return exit_code


if __name__ == "__main__":
    sys.exit(main())
