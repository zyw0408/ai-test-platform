#!/usr/bin/env python3
# -*- coding: utf-8 -*-
r"""
NewAPI / 品度云 管理员日志精确抓取与报表导出工具
专为自动化脚本与 AI 快速执行设计：
1. 凭据全自动探测：优先系统环境变量，次选 Windows 注册表 HKCU\Environment 中的 NEWAPI_ADMIN_ACCESS_TOKEN / NEWAPI_ADMIN_KEY。
2. 防全表扫描保护：强制要求 start 与 end 时间戳，杜绝两亿级大表 count(*) 卡死（从 20s+ 缩短至 100ms）。
3. 批量流式分页：采用 page_size=100 最大分页拉取。
4. 深度解析：自动提取 other.admin_info.use_channel (判断 Fallback)、首字耗时 (FRT)、otps、费用折算。
5. 标准化输出：默认生成 Excel 与 CSV 到 reports/ 目录，首列严格固定为请求ID。
"""

import os
import sys
import json
import ssl
import time
import argparse
import datetime
import urllib.request
import urllib.parse
from typing import Dict, Any, List, Optional

def get_admin_pat(site: str = "cn") -> str:
    """
    自动获取指定站点的 NewAPI 管理员 PAT / Access Token。

    多站点命名：PINDU_<SITE>_PAT，SITE ∈ {CN, GLOBAL, VIDEO}。
    国内站额外回落历史变量 NEWAPI_ADMIN_ACCESS_TOKEN / NEWAPI_ADMIN_KEY / PINDU_PAT / NEWAPI_KEY。
    """
    try:
        sys.path.insert(0, str(__import__("pathlib").Path(__file__).resolve().parent))
        import site_creds
        pat = site_creds.resolve(site, "pat")
        if pat:
            return pat
        raise ValueError(
            f"未配置 {site_creds.SITES[site_creds.normalize_site(site)]['label']} 的管理员 PAT，"
            f"请设置环境变量 {site_creds.SITES[site_creds.normalize_site(site)]['prefix']}_PAT"
        )
    except ImportError:
        pass

    # 模块缺失时的兜底：只认国内站历史变量
    pat = (
        os.getenv("NEWAPI_ADMIN_ACCESS_TOKEN")
        or os.getenv("NEWAPI_ADMIN_KEY")
        or os.getenv("PINDU_PAT")
        or os.getenv("NEWAPI_KEY")
    )
    if not pat and sys.platform == "win32":
        try:
            import winreg
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Environment") as k:
                for name in ("NEWAPI_ADMIN_ACCESS_TOKEN", "NEWAPI_ADMIN_KEY"):
                    try:
                        val, _ = winreg.QueryValueEx(k, name)
                        if val and val.strip():
                            pat = val.strip()
                            break
                    except Exception:
                        pass
        except Exception:
            pass
    if not pat:
        raise ValueError("无法获取有效的管理员凭据！请配置环境变量 PINDU_CN_PAT（或历史变量 NEWAPI_ADMIN_ACCESS_TOKEN）。")
    return pat


def resolve_site_url(site: str, explicit_url: str = None) -> str:
    """站点根地址：显式 --url 优先，其次 PINDU_<SITE>_BASE_URL，最后内置默认值"""
    if explicit_url:
        return explicit_url.rstrip("/")
    try:
        sys.path.insert(0, str(__import__("pathlib").Path(__file__).resolve().parent))
        import site_creds
        return site_creds.base_url(site)
    except ImportError:
        return "https://www.pinducloud.com.cn"

def parse_time_to_ts(time_str: str) -> int:
    """支持 YYYY-MM-DD HH:MM:SS 或纯时间戳"""
    time_str = time_str.strip()
    if time_str.isdigit():
        return int(time_str)
    try:
        dt = datetime.datetime.strptime(time_str, "%Y-%m-%d %H:%M:%S")
        return int(dt.timestamp())
    except ValueError:
        try:
            dt = datetime.datetime.strptime(time_str, "%Y-%m-%d %H:%M")
            return int(dt.timestamp())
        except ValueError:
            dt = datetime.datetime.strptime(time_str, "%Y-%m-%d")
            return int(dt.timestamp())

def fetch_logs(
    base_url: str,
    pat: str,
    start_ts: int,
    end_ts: int,
    token_name: Optional[str] = None,
    username: Optional[str] = None,
    model_name: Optional[str] = None,
    channel_id: Optional[int] = None,
    page_size: int = 100
) -> List[Dict[str, Any]]:
    """分页拉取日志"""
    base_url = base_url.rstrip("/")
    ctx = ssl.create_default_context()
    all_logs = []
    # NewAPI /api/log/ 的 p 是 1-based：p=0 与 p=1 都返回第一页，
    # 从 0 起翻会重复首页并在尾部漏掉 (total - 20*page_size) 条。必须从 1 起。
    page = 1

    print(f"[*] 开始拉取日志: URL={base_url}, 时间戳区间={start_ts} ~ {end_ts}, Token={token_name or '全部'}, User={username or '全部'}")

    while True:
        params = {
            "p": page,
            "page_size": page_size,
            "start_timestamp": start_ts,
            "end_timestamp": end_ts,
        }
        if token_name:
            params["token_name"] = token_name
        if username:
            params["username"] = username
        if model_name:
            params["model_name"] = model_name
        if channel_id:
            params["channel"] = channel_id

        query_str = urllib.parse.urlencode(params)
        url = f"{base_url}/api/log/?{query_str}"
        req = urllib.request.Request(url, headers={"Authorization": f"Bearer {pat}"})

        t0 = time.time()
        try:
            with urllib.request.urlopen(req, context=ctx, timeout=30) as resp:
                t1 = time.time()
                res = json.loads(resp.read().decode("utf-8"))
                if not res.get("success", False):
                    err_msg = res.get("message", "Unknown error")
                    raise RuntimeError(f"API 返回错误: {err_msg}")
                
                data = res.get("data", {})
                items = data.get("items", [])
                total = data.get("total", 0)
                
                if page == 1:
                    print(f"[*] 接口命中总记录数: {total} 条 (第 1 页响应耗时: {round(t1 - t0, 2)}s)")

                if not items:
                    break

                all_logs.extend(items)
                print(f"[*] 已抓取 {len(all_logs)} / {total} 条记录...")

                if len(items) < page_size or len(all_logs) >= total:
                    break
                page += 1
        except Exception as e:
            print(f"[!] 拉取第 {page} 页失败: {e}", file=sys.stderr)
            raise

    return all_logs

def process_and_export(
    logs: List[Dict[str, Any]],
    output_prefix: str,
    filter_no_fallback: bool = True
) -> Dict[str, str]:
    """清洗字段并导出为 Excel 与 CSV"""
    records_success = []
    records_all = []

    for it in logs:
        other_raw = it.get("other", "")
        other = {}
        if other_raw:
            try:
                other = json.loads(other_raw)
            except Exception:
                pass

        admin_info = other.get("admin_info", {})
        use_channel = admin_info.get("use_channel", [])
        
        is_fallback = len(use_channel) > 1
        if filter_no_fallback and is_fallback:
            continue

        created_at = it.get("created_at", 0)
        time_str = datetime.datetime.fromtimestamp(created_at).strftime("%Y-%m-%d %H:%M:%S")
        username = it.get("username", "")
        token_name = it.get("token_name", "")
        model_name = it.get("model_name", "")
        p_tokens = it.get("prompt_tokens", 0)
        c_tokens = it.get("completion_tokens", 0)
        use_time = it.get("use_time", 0)
        quota = it.get("quota", 0)
        cost_usd = round(quota / 500000.0, 6)
        otps = round(c_tokens / use_time, 2) if use_time > 0 and c_tokens > 0 else 0.0
        channel = it.get("channel", "")
        channels_str = "->".join(use_channel) if use_channel else str(channel)
        req_id = it.get("request_id", "")
        upstream_req_id = it.get("upstream_request_id", "")
        log_type = it.get("type")
        status_code = other.get("status_code", 200 if log_type == 2 else 429)

        frt_ms = other.get("frt")
        if frt_ms is not None and isinstance(frt_ms, (int, float)) and frt_ms > 0:
            frt_display_ms = int(round(frt_ms))
            frt_display_s = round(frt_ms / 1000.0, 2)
        else:
            frt_display_ms = "-"
            frt_display_s = "-"

        row = {
            "请求ID": req_id,
            "时间": time_str,
            "用户": username,
            "令牌": token_name,
            "输入输出": f"{p_tokens} / {c_tokens}",
            "输入Token": p_tokens,
            "输出Token": c_tokens,
            "首字耗时 (ms)": frt_display_ms,
            "首字耗时 (s)": frt_display_s,
            "otps": otps,
            "费用 (Quota)": quota,
            "费用 ($)": cost_usd,
            "耗时 (秒)": use_time,
            "模型": model_name,
            "渠道": channel,
            "渠道链路": channels_str,
            "上游请求ID": upstream_req_id,
            "日志类型": "成功消费" if log_type == 2 else f"重试前报错({status_code})"
        }
        records_all.append(row)
        if log_type == 2:
            records_success.append(row)

    os.makedirs("reports", exist_ok=True)
    excel_path = f"reports/{output_prefix}.xlsx"
    csv_path = f"reports/{output_prefix}.csv"

    try:
        import pandas as pd
        df_success = pd.DataFrame(records_success)
        df_all = pd.DataFrame(records_all)

        with pd.ExcelWriter(excel_path, engine="openpyxl") as writer:
            df_success.to_excel(writer, sheet_name=f"成功请求({len(records_success)}条)", index=False)
            df_all.to_excel(writer, sheet_name=f"全部记录({len(records_all)}条)", index=False)

        df_success.to_csv(csv_path, index=False, encoding="utf-8-sig")
    except ImportError:
        # 降级采用 CSV 输出
        import csv
        if records_success:
            keys = list(records_success[0].keys())
            with open(csv_path, "w", newline="", encoding="utf-8-sig") as f:
                w = csv.DictWriter(f, fieldnames=keys)
                w.writeheader()
                w.writerows(records_success)
        print("[!] 未检测到 pandas/openpyxl，已降级输出标准 CSV 文件。")

    print(f"[*] 导出完成: \n  - Excel: {excel_path}\n  - CSV: {csv_path}")
    print(f"[*] 记录汇总: 成功消费记录 {len(records_success)} 条, 筛选后总记录 {len(records_all)} 条")
    return {"excel": excel_path, "csv": csv_path}

def main():
    parser = argparse.ArgumentParser(description="NewAPI / 品度云 日志检索与导出工具")
    parser.add_argument("--site", default="cn", choices=["cn", "global", "video"],
                        help="站点标识: cn=国内站 / global=国外站 / video=video站 (默认: cn)，决定取哪套 PINDU_<SITE>_* 凭据")
    parser.add_argument("--url", default=None, help="显式覆盖站点 URL（缺省按 --site 取 PINDU_<SITE>_BASE_URL 或内置默认值）")
    parser.add_argument("--start", required=True, help="起始时间 (YYYY-MM-DD HH:MM:SS 或时间戳)")
    parser.add_argument("--end", required=True, help="结束时间 (YYYY-MM-DD HH:MM:SS 或时间戳)")
    parser.add_argument("--token", help="令牌名称 (如: zy-k3.1)")
    parser.add_argument("--user", help="用户名 (如: 澜景智能)")
    parser.add_argument("--model", help="模型名称")
    parser.add_argument("--channel", type=int, help="渠道号")
    parser.add_argument("--no-fallback", action="store_true", default=True, help="是否仅导出无 Fallback (直通无切渠) 的记录 (默认: True)")
    parser.add_argument("--all-logs", action="store_true", help="导出全部记录 (不过滤 Fallback)")
    parser.add_argument("--output", default="newapi_exported_logs", help="输出文件名前缀 (默认: newapi_exported_logs)")

    args = parser.parse_args()

    pat = get_admin_pat(args.site)
    site_url = resolve_site_url(args.site, args.url)
    start_ts = parse_time_to_ts(args.start)
    end_ts = parse_time_to_ts(args.end)

    if start_ts >= end_ts:
        print("[!] 错误: 起始时间必须早于结束时间！", file=sys.stderr)
        sys.exit(1)

    filter_fallback = not args.all_logs

    raw_logs = fetch_logs(
        base_url=site_url,
        pat=pat,
        start_ts=start_ts,
        end_ts=end_ts,
        token_name=args.token,
        username=args.user,
        model_name=args.model,
        channel_id=args.channel
    )

    if not raw_logs:
        print("[*] 目标时间区间内未检索到任何符合条件的日志记录。")
        return

    process_and_export(
        logs=raw_logs,
        output_prefix=args.output,
        filter_no_fallback=filter_fallback
    )

if __name__ == "__main__":
    main()
