#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""NewAPI 管理员专属日志检索与流量排查工具 (NewAPI Admin Log Fetcher).

基于管理员/PAT 权限，通过占位符与多维参数过滤（用户/渠道/令牌/分组/时间段），
实现 NewAPI 网关调用日志的高效批量刷取、链路定位与统计分析。
"""

import argparse
import datetime
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Dict, List, Optional, Tuple


def get_admin_token() -> str:
    """从环境变量或本地环境安全获取管理访问凭据 (优先 PAT/AccessToken)."""
    # 优先使用管理面板专用 PAT 或访问 Token
    token = (
        os.getenv("NEWAPI_ADMIN_ACCESS_TOKEN")
        or os.getenv("NEWAPI_PAT")
        or os.getenv("NEWAPI_TOKEN")
        or os.getenv("PINDU_TOKEN")
        or os.getenv("PINDU_PAT")
        or os.getenv("NEWAPI_ADMIN_KEY")
    )
    if token:
        return token.strip()

    # 尝试从当前工作目录的 .env 文件加载
    for env_path in [".env", "测试参数和key.env", "../.env"]:
        if os.path.exists(env_path):
            try:
                with open(env_path, "r", encoding="utf-8") as f:
                    for line in f:
                        line = line.strip()
                        if line.startswith("#") or not line or "=" not in line:
                            continue
                        k, v = line.split("=", 1)
                        k, v = k.strip(), v.strip()
                        if k in ("PINDU_TOKEN", "PINDU_PAT", "NEWAPI_ADMIN_ACCESS_TOKEN", "NEWAPI_TOKEN"):
                            if v:
                                return v
            except Exception:
                pass

    raise ValueError(
        "未检测到管理员访问令牌！请设置环境变量 NEWAPI_ADMIN_ACCESS_TOKEN、NEWAPI_PAT 或 NEWAPI_TOKEN。"
    )


def get_base_url(cli_url: Optional[str] = None) -> str:
    """获取 NewAPI 基础网关地址."""
    if cli_url:
        return cli_url.rstrip("/")
    url = (
        os.getenv("NEWAPI_BASE_URL")
        or os.getenv("PINDU_API_BASE")
        or os.getenv("GATEWAY_URL")
    )
    if url:
        return url.rstrip("/")
    # 尝试读取 .env
    if os.path.exists(".env"):
        try:
            with open(".env", "r", encoding="utf-8") as f:
                for line in f:
                    if line.startswith("PINDU_API_BASE=") or line.startswith("NEWAPI_BASE_URL="):
                        return line.split("=", 1)[1].strip().rstrip("/")
        except Exception:
            pass
    return "http://127.0.0.1:3000"


def parse_relative_time(relative_str: str) -> int:
    """解析相对时间字符串 (如 30m, 1h, 24h, 7d, 30d) 为过去的秒数."""
    match = re.match(r"^(\d+)([smhd])$", relative_str.strip().lower())
    if not match:
        raise ValueError(f"无法识别的相对时间格式: '{relative_str}'，支持格式如: 15m, 1h, 24h, 7d")
    val, unit = int(match.group(1)), match.group(2)
    multipliers = {"s": 1, "m": 60, "h": 3600, "d": 86400}
    return val * multipliers[unit]


def parse_time_range(
    since: Optional[str] = None,
    start_str: Optional[str] = None,
    end_str: Optional[str] = None,
) -> Tuple[Optional[int], Optional[int]]:
    """解析时间区间为 Unix 秒级时间戳 (start_timestamp, end_timestamp)."""
    now_ts = int(time.time())

    # 1. 优先使用 since 相对时间
    if since:
        delta_sec = parse_relative_time(since)
        return now_ts - delta_sec, now_ts

    start_ts = None
    end_ts = None

    # 2. 绝对时间解析
    time_formats = [
        "%Y-%m-%d %H:%M:%S",
        "%Y-%m-%d %H:%M",
        "%Y-%m-%d",
        "%Y/%m/%d %H:%M:%S",
        "%Y/%m/%d",
    ]

    if start_str:
        for fmt in time_formats:
            try:
                dt = datetime.datetime.strptime(start_str.strip(), fmt)
                start_ts = int(dt.timestamp())
                break
            except ValueError:
                continue
        if start_ts is None:
            raise ValueError(f"无法解析开始时间: '{start_str}'，示例格式: '2026-10-18 00:00:00'")

    if end_str:
        for fmt in time_formats:
            try:
                dt = datetime.datetime.strptime(end_str.strip(), fmt)
                end_ts = int(dt.timestamp())
                break
            except ValueError:
                continue
        if end_ts is None:
            raise ValueError(f"无法解析结束时间: '{end_str}'，示例格式: '2026-10-18 23:59:59'")

    return start_ts, end_ts


def parse_query_placeholder(query_str: str) -> Dict[str, Any]:
    """解析形如 '{user=bob, channel=252, time=24h, model=kimi-k3}' 的占位格式字符串."""
    res = {}
    clean_str = query_str.strip()
    if clean_str.startswith("{") and clean_str.endswith("}"):
        clean_str = clean_str[1:-1]

    parts = [p.strip() for p in clean_str.split(",") if p.strip()]
    for part in parts:
        if "=" in part:
            k, v = part.split("=", 1)
            k, v = k.strip().lower(), v.strip()
            # 字段别名映射
            alias_map = {
                "u": "username",
                "user": "username",
                "username": "username",
                "c": "channel",
                "channel": "channel",
                "channel_id": "channel",
                "t": "token_name",
                "token": "token_name",
                "token_name": "token_name",
                "m": "model_name",
                "model": "model_name",
                "model_name": "model_name",
                "g": "group",
                "group": "group",
                "time": "since",
                "since": "since",
                "start": "start_time",
                "end": "end_time",
                "req": "request_id",
                "request_id": "request_id",
                "type": "type",
            }
            norm_key = alias_map.get(k, k)
            res[norm_key] = v
    return res


def fetch_logs(
    base_url: str,
    token: str,
    channel: Optional[int] = None,
    username: Optional[str] = None,
    token_name: Optional[str] = None,
    group: Optional[str] = None,
    model_name: Optional[str] = None,
    request_id: Optional[str] = None,
    log_type: Optional[int] = None,
    start_ts: Optional[int] = None,
    end_ts: Optional[int] = None,
    page_size: int = 50,
    max_count: int = 100,
    timeout: int = 20,
) -> Tuple[List[Dict[str, Any]], int]:
    """从 NewAPI /api/log/ 分页拉取管理员可见日志."""
    clean_token = token.strip()
    auth_header = clean_token if clean_token.startswith("Bearer ") else f"Bearer {clean_token}"

    all_logs = []
    page = 0
    total_remote = 0

    while len(all_logs) < max_count:
        params: Dict[str, Any] = {
            "p": page,
            "page_size": min(page_size, max_count - len(all_logs)),
        }
        if channel is not None:
            params["channel"] = channel
        if username:
            params["username"] = username
        if token_name:
            params["token_name"] = token_name
        if group:
            params["group"] = group
        if model_name:
            params["model_name"] = model_name
        if request_id:
            params["request_id"] = request_id
        if log_type is not None:
            params["type"] = log_type
        if start_ts is not None:
            params["start_timestamp"] = start_ts
        if end_ts is not None:
            params["end_timestamp"] = end_ts

        query_string = urllib.parse.urlencode(params)
        url = f"{base_url}/api/log/?{query_string}"

        req = urllib.request.Request(
            url,
            headers={
                "Authorization": auth_header,
                "Content-Type": "application/json",
            },
            method="GET",
        )

        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                data = json.loads(resp.read().decode("utf-8"))
                if not data.get("success", False):
                    raise RuntimeError(f"NewAPI 返回错误: {data.get('message', '未知错误')}")

                page_data = data.get("data", {})
                items = page_data.get("items", []) or []
                total_remote = page_data.get("total", 0)

                if not items:
                    break

                all_logs.extend(items)
                if len(items) < params["page_size"]:
                    break
                page += 1

        except urllib.error.HTTPError as e:
            err_body = e.read().decode("utf-8", errors="ignore")
            if e.code == 401:
                raise PermissionError("HTTP 401 未授权：请检查管理员访问 Token / PAT 是否正确或已过期。")
            elif e.code == 403:
                raise PermissionError("HTTP 403 权限不足：当前 Token 所属用户不具备管理员权限。")
            raise RuntimeError(f"请求失败 HTTP {e.code}: {err_body}")

    return all_logs[:max_count], total_remote


def format_timestamp(ts: int) -> str:
    """格式化秒级时间戳为本地时间字符串."""
    if not ts:
        return "-"
    return datetime.datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M:%S")


def render_markdown_table(logs: List[Dict[str, Any]]) -> str:
    """将日志渲染为漂亮的 Markdown 终端表格."""
    if not logs:
        return "_未检索到匹配的日志记录。_"

    headers = [
        "时间 (Created)",
        "用户 (User)",
        "渠道 (Ch)",
        "分组 (Group)",
        "令牌 (Token)",
        "模型 (Model)",
        "耗时(ms)",
        "Tokens (P/C/Total)",
        "额度(Quota)",
    ]

    lines = [
        "| " + " | ".join(headers) + " |",
        "| " + " | ".join(["---"] * len(headers)) + " |",
    ]

    for log in logs:
        t_str = format_timestamp(log.get("created_at", 0))
        user = log.get("username", "-")
        channel = str(log.get("channel") or log.get("channel_id") or "-")
        channel_name = log.get("channel_name", "")
        if channel_name:
            channel_display = f"{channel} ({channel_name})"
        else:
            channel_display = channel
        group = log.get("group", "-")
        token_name = log.get("token_name", "-")
        model = log.get("model_name", "-")
        use_time = str(log.get("use_time", 0))

        p_tok = log.get("prompt_tokens", 0)
        c_tok = log.get("completion_tokens", 0)
        tok_str = f"{p_tok} / {c_tok} / {p_tok + c_tok}"
        quota = str(log.get("quota", 0))

        row = [
            t_str,
            user,
            channel_display,
            group,
            token_name,
            model,
            use_time,
            tok_str,
            quota,
        ]
        lines.append("| " + " | ".join(row) + " |")

    return "\n".join(lines)


def render_summary_report(logs: List[Dict[str, Any]], total_matched: int) -> str:
    """输出聚合统计分析报告."""
    count = len(logs)
    if count == 0:
        return "无统计数据。"

    total_tokens = sum(l.get("prompt_tokens", 0) + l.get("completion_tokens", 0) for l in logs)
    total_quota = sum(l.get("quota", 0) for l in logs)
    use_times = [l.get("use_time", 0) for l in logs if l.get("use_time", 0) > 0]
    avg_latency = (sum(use_times) / len(use_times)) if use_times else 0

    model_counts: Dict[str, int] = {}
    channel_counts: Dict[str, int] = {}
    for l in logs:
        m = l.get("model_name", "未知")
        model_counts[m] = model_counts.get(m, 0) + 1
        c = str(l.get("channel") or l.get("channel_id") or "未知")
        channel_counts[c] = channel_counts.get(c, 0) + 1

    summary_lines = [
        "### 📊 日志聚合统计概览",
        f"- **总匹配记录数**：{total_matched} 条（本次获取展现前 {count} 条）",
        f"- **平均请求耗时**：`{avg_latency:.1f} ms`",
        f"- **总消耗 Tokens**：`{total_tokens:,}` (总额度消费: `{total_quota:,}`)",
        "- **模型调用分布**：" + ", ".join([f"`{m}`: {cnt}次" for m, cnt in model_counts.items()]),
        "- **渠道流量分布**：" + ", ".join([f"渠道 `{c}`: {cnt}次" for c, cnt in channel_counts.items()]),
    ]
    return "\n".join(summary_lines)


def run_self_test():
    """本地单元自测，无需网络与真实 Token."""
    print("=== 开始运行 log_fetcher 本地自测 ===")
    # 1. 测试相对时间解析
    sec = parse_relative_time("1h")
    assert sec == 3600, f"Expected 3600, got {sec}"
    sec_day = parse_relative_time("3d")
    assert sec_day == 3 * 86400, f"Expected 259200, got {sec_day}"
    print("[PASS] 相对时间解析通过")

    # 2. 测试占位符字符串解析
    q = "{user=alice, channel=252, time=24h, model=kimi-k3, group=default}"
    parsed = parse_query_placeholder(q)
    assert parsed["username"] == "alice"
    assert parsed["channel"] == "252"
    assert parsed["since"] == "24h"
    assert parsed["model_name"] == "kimi-k3"
    assert parsed["group"] == "default"
    print("[PASS] 占位格式解析通过: ", parsed)

    # 3. 测试绝对时间解析
    st, et = parse_time_range(start_str="2026-10-18 00:00:00", end_str="2026-10-18 12:00:00")
    assert st is not None and et is not None and et > st
    print(f"[PASS] 绝对时间转换通过: start={st}, end={et}")

    # 4. 测试表格与汇总生成
    mock_logs = [
        {
            "id": 1001,
            "created_at": int(time.time()) - 120,
            "username": "root",
            "token_name": "test-token",
            "model_name": "kimi-k3",
            "channel_id": 252,
            "group": "vip",
            "use_time": 2450,
            "prompt_tokens": 120,
            "completion_tokens": 340,
            "quota": 4600,
        }
    ]
    tbl = render_markdown_table(mock_logs)
    rpt = render_summary_report(mock_logs, 1)
    assert "kimi-k3" in tbl
    assert "2450" in tbl
    assert "总匹配记录数" in rpt
    print("[PASS] Markdown 表格与统计报告渲染测试通过")
    print("\n自测渲染示例:\n" + tbl + "\n\n" + rpt)
    print("\n=== 全部自测用例通过！ ===")


def main():
    parser = argparse.ArgumentParser(
        description="NewAPI 管理员专属日志检索与流量排查工具 (支持占位符与多维过滤)"
    )
    # 占位模式入参
    parser.add_argument(
        "--query", "-q",
        type=str,
        help="占位过滤模式，如 '{user=admin, channel=252, time=24h, model=kimi-k3}'",
    )
    # 离散过滤参数
    parser.add_argument("--channel", "-c", type=int, help="按渠道 ID 过滤 (如 252)")
    parser.add_argument("--user", "-u", type=str, help="按用户名过滤 (如 root, bob)")
    parser.add_argument("--token-name", "-t", type=str, help="按令牌名称过滤")
    parser.add_argument("--group", "-g", type=str, help="按分组名称过滤 (如 default, vip)")
    parser.add_argument("--model", "-m", type=str, help="按请求模型名称过滤 (如 kimi-k3)")
    parser.add_argument("--request-id", type=str, help="按请求 Request ID 过滤")
    parser.add_argument("--type", type=int, help="日志类型 (1:充值, 2:消费调用)")

    # 时间过滤参数
    parser.add_argument("--since", type=str, help="相对时间窗口 (如 30m, 1h, 24h, 7d)")
    parser.add_argument("--start", type=str, help="开始时间 (如 '2026-10-18 00:00:00')")
    parser.add_argument("--end", type=str, help="结束时间 (如 '2026-10-18 23:59:59')")

    # 分页与导出控制
    parser.add_argument("--limit", type=int, default=50, help="最多获取的日志条数 (默认 50)")
    parser.add_argument("--url", type=str, help="NewAPI 网关地址 (默认从环境变量读取)")
    parser.add_argument("--out", type=str, help="将抓取到的原始日志保存为 JSON 路径")
    parser.add_argument("--json", action="store_true", help="直接在终端输出完整 JSON")
    parser.add_argument("--self-test", action="store_true", help="运行本地离线功能自测")

    args = parser.parse_args()

    if args.self_test:
        run_self_test()
        return

    # 合并占位符参数与离散参数
    channel = args.channel
    user = args.user
    token_name = args.token_name
    group = args.group
    model_name = args.model
    req_id = args.request_id
    log_type = args.type
    since = args.since
    start_str = args.start
    end_str = args.end

    if args.query:
        parsed_q = parse_query_placeholder(args.query)
        if "channel" in parsed_q:
            channel = int(parsed_q["channel"])
        if "username" in parsed_q:
            user = parsed_q["username"]
        if "token_name" in parsed_q:
            token_name = parsed_q["token_name"]
        if "group" in parsed_q:
            group = parsed_q["group"]
        if "model_name" in parsed_q:
            model_name = parsed_q["model_name"]
        if "request_id" in parsed_q:
            req_id = parsed_q["request_id"]
        if "type" in parsed_q:
            log_type = int(parsed_q["type"])
        if "since" in parsed_q:
            since = parsed_q["since"]
        if "start_time" in parsed_q:
            start_str = parsed_q["start_time"]
        if "end_time" in parsed_q:
            end_str = parsed_q["end_time"]

    # 默认时间窗口：若未指定任何时间，默认查询最近 24 小时
    if not since and not start_str and not end_str:
        since = "24h"

    try:
        start_ts, end_ts = parse_time_range(since, start_str, end_str)
        admin_token = get_admin_token()
        base_url = get_base_url(args.url)
    except Exception as e:
        print(f"[Error] 参数或环境错误: {e}", file=sys.stderr)
        sys.exit(1)

    print(f"[Info] 正在从网关 {base_url} 检索日志...", file=sys.stderr)
    filter_desc = []
    if channel: filter_desc.append(f"渠道={channel}")
    if user: filter_desc.append(f"用户={user}")
    if token_name: filter_desc.append(f"令牌={token_name}")
    if group: filter_desc.append(f"分组={group}")
    if model_name: filter_desc.append(f"模型={model_name}")
    if start_ts: filter_desc.append(f"从={format_timestamp(start_ts)}")
    if end_ts: filter_desc.append(f"至={format_timestamp(end_ts)}")
    print(f"[Info] 过滤条件: {', '.join(filter_desc) if filter_desc else '全部'}", file=sys.stderr)

    try:
        logs, total = fetch_logs(
            base_url=base_url,
            token=admin_token,
            channel=channel,
            username=user,
            token_name=token_name,
            group=group,
            model_name=model_name,
            request_id=req_id,
            log_type=log_type,
            start_ts=start_ts,
            end_ts=end_ts,
            max_count=args.limit,
        )
    except Exception as e:
        print(f"[Error] 日志检索失败: {e}", file=sys.stderr)
        sys.exit(2)

    # 保存 JSON 输出
    if args.out:
        with open(args.out, "w", encoding="utf-8") as f:
            json.dump(logs, f, ensure_ascii=False, indent=2)
        print(f"[Info] 已将 {len(logs)} 条日志成功保存至文件: {args.out}", file=sys.stderr)

    if args.json:
        print(json.dumps(logs, ensure_ascii=False, indent=2))
        return

    # 输出 Markdown 终端表格与汇总统计
    table_md = render_markdown_table(logs)
    summary_md = render_summary_report(logs, total)
    print("\n" + table_md + "\n\n" + summary_md)


if __name__ == "__main__":
    main()
