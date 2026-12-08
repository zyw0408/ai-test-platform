#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""NewAPI 管理员专属渠道直连与占位解析器 (NewAPI Admin Channel Router & Precheck Harness).

本模块用于在无需修改 NewAPI 源码及渠道分组的前提下：
1. 通过管理员 Token 自动拼接 -<ChannelId> 生成直连 Key；
2. 在测试前执行渠道状态与模型连通性预检 (Precheck)；
3. 支持模型名/渠道号占位符的解析与自动注入测试环境。
"""

import argparse
import json
import os
import re
import sys
import time
import urllib.error
import urllib.request
from typing import Any, Dict, List, Optional, Tuple


def get_admin_token() -> str:
    """从环境变量安全获取管理员 Token 或基础 Key."""
    token = (
        os.getenv("NEWAPI_ADMIN_KEY")
        or os.getenv("NEWAPI_ADMIN_TOKEN")
        or os.getenv("NEWAPI_KEY")
        or os.getenv("API_KEY")
    )
    if not token and sys.platform == "win32":
        try:
            import winreg
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Environment") as key:
                val, _ = winreg.QueryValueEx(key, "NEWAPI_ADMIN_KEY")
                if val:
                    token = val
        except Exception:
            pass
    if not token:
        raise ValueError(
            "未检测到管理员密钥！请设置环境变量 NEWAPI_ADMIN_KEY 或 NEWAPI_KEY。"
        )
    return token.strip()


def verify_admin_privilege(base_url: str, admin_token: str, timeout: int = 5) -> Tuple[bool, str]:
    """验证 Token 是否具备管理员权限 (通过尝试请求 /api/channel 探测).

    返回: (is_admin, message)
    """
    clean_token = admin_token.strip()
    bearer_val = clean_token if clean_token.startswith("Bearer ") else f"Bearer {clean_token}"

    url = f"{base_url.rstrip('/')}/api/channel/?p=0&page_size=1"
    req = urllib.request.Request(
        url,
        headers={
            "Authorization": bearer_val,
            "Content-Type": "application/json",
        },
        method="GET",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            data = json.loads(resp.read().decode("utf-8"))
            if data.get("success", False):
                return True, "管理员权限验证通过"
            return False, f"鉴权失败: {data.get('message', '未知错误')}"
    except urllib.error.HTTPError as e:
        if e.code == 403:
            return False, "权限不足：该 Token 所属用户不是管理员，无法使用指定渠道特权"
        if e.code == 401:
            return False, "无效的 Token 凭据 (HTTP 401)"
        return False, f"请求 NewAPI 接口失败: HTTP {e.code} - {e.reason}"
    except Exception as e:
        return False, f"网络连接探测异常: {str(e)}"


def get_channel_details(base_url: str, admin_token: str, channel_id: int, timeout: int = 8) -> Tuple[bool, Dict[str, Any], str]:
    """通过管理员接口获取指定渠道的配置详情及所支持的模型列表.

    接口: GET /api/channel/{id}
    """
    clean_token = admin_token.strip()
    bearer_val = clean_token if clean_token.startswith("Bearer ") else f"Bearer {clean_token}"

    url = f"{base_url.rstrip('/')}/api/channel/{channel_id}"
    req = urllib.request.Request(
        url,
        headers={
            "Authorization": bearer_val,
            "Content-Type": "application/json",
        },
        method="GET",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            data = json.loads(resp.read().decode("utf-8"))
            if data.get("success", False):
                channel_data = data.get("data", {})
                return True, channel_data, "获取渠道配置成功"
            return False, {}, f"获取渠道失败: {data.get('message', '未知错误')}"
    except urllib.error.HTTPError as e:
        return False, {}, f"请求渠道详情失败: HTTP {e.code} - {e.reason}"
    except Exception as e:
        return False, {}, f"连接渠道接口异常: {str(e)}"


def build_channel_pinned_key(admin_token: str, channel_id: int) -> str:
    """核心算法：剥离已有的旧渠道后缀，并附加目标渠道 ID."""
    token = admin_token.strip()
    match = re.match(r"^(sk-[a-zA-Z0-9]+)(-\d+)?$", token)
    if match:
        base_key = match.group(1)
    else:
        parts = token.split("-")
        if len(parts) > 1 and parts[-1].isdigit():
            base_key = "-".join(parts[:-1])
        else:
            base_key = token

    return f"{base_key}-{channel_id}"


def precheck_model_connectivity(
    base_url: str,
    admin_token: str,
    channel_id: int,
    model_name: str,
    timeout: int = 12
) -> Tuple[bool, Dict[str, Any], str]:
    """使用 Pinned Key (sk-xxx-{channel_id}) 针对目标模型执行极简 1-token 探活.

    验证该渠道对应该模型能否真正跑通请求并返回有效响应。
    """
    pinned_key = build_channel_pinned_key(admin_token, channel_id)
    endpoint = f"{base_url.rstrip('/')}/v1/chat/completions"

    payload = {
        "model": model_name,
        "messages": [{"role": "user", "content": "ping"}],
        "max_tokens": 1,
        "stream": False,
    }
    req_body = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(
        endpoint,
        data=req_body,
        headers={
            "Authorization": f"Bearer {pinned_key}",
            "Content-Type": "application/json",
        },
        method="POST",
    )

    start_t = time.time()
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            elapsed_ms = round((time.time() - start_t) * 1000, 1)
            status_code = resp.getcode()
            res_json = json.loads(resp.read().decode("utf-8"))
            choices = res_json.get("choices", [])
            reply_text = ""
            if choices and "message" in choices[0]:
                reply_text = choices[0]["message"].get("content", "")
            return True, {
                "status_code": status_code,
                "latency_ms": elapsed_ms,
                "reply_sample": reply_text[:50],
                "model_returned": res_json.get("model", model_name),
            }, "连通性探活成功"
    except urllib.error.HTTPError as e:
        elapsed_ms = round((time.time() - start_t) * 1000, 1)
        err_msg = ""
        try:
            err_body = e.read().decode("utf-8", errors="replace")
            err_msg = err_body[:200]
        except Exception:
            err_msg = e.reason
        return False, {
            "status_code": e.code,
            "latency_ms": elapsed_ms,
            "error_body": err_msg,
        }, f"HTTP 异常状态码: {e.code}"
    except Exception as e:
        elapsed_ms = round((time.time() - start_t) * 1000, 1)
        return False, {
            "status_code": 0,
            "latency_ms": elapsed_ms,
            "error_body": str(e),
        }, f"网络或请求异常: {str(e)}"


def resolve_placeholders(
    command_or_arg: str,
    channel_id: int,
    model_name: str,
    admin_token: str,
    base_url: Optional[str] = None,
) -> str:
    """解析命令行参数或配置字符串中的占位符."""
    pinned_key = build_channel_pinned_key(admin_token, channel_id)
    replacements = {
        "{channel_id}": str(channel_id),
        "{{channel_id}}": str(channel_id),
        "{channel}": str(channel_id),
        "{{channel}}": str(channel_id),
        "{model}": model_name,
        "{{model}}": model_name,
        "{pinned_key}": pinned_key,
        "{{pinned_key}}": pinned_key,
    }
    if base_url:
        replacements["{base_url}"] = base_url.rstrip("/")
        replacements["{{base_url}}"] = base_url.rstrip("/")

    res = command_or_arg
    for placeholder, val in replacements.items():
        res = res.replace(placeholder, val)
    return res


def export_test_env(channel_id: int, model_name: str, admin_token: str, base_url: Optional[str] = None) -> Dict[str, str]:
    """生成给测试脚本使用的预注入环境变量字典."""
    pinned_key = build_channel_pinned_key(admin_token, channel_id)
    env_vars = {
        "API_KEY": pinned_key,
        "OPENAI_API_KEY": pinned_key,
        "MODEL_NAME": model_name,
        "TARGET_CHANNEL_ID": str(channel_id),
    }
    if base_url:
        env_vars["GATEWAY_URL"] = base_url.rstrip("/")
        env_vars["OPENAI_BASE_URL"] = f"{base_url.rstrip('/')}/v1"
    return env_vars


def main():
    parser = argparse.ArgumentParser(
        description="NewAPI 管理员专属渠道直连、预检探活与占位解析工具"
    )
    parser.add_argument("--channel", "-c", type=int, default=None, help="目标渠道 ID (必须明确指定)")
    parser.add_argument("--model", "-m", type=str, default="", help="请求模型名称")
    parser.add_argument("--url", "-u", type=str, default="", help="NewAPI 网关地址 (如 http://127.0.0.1:3001)")
    parser.add_argument("--verify", action="store_true", help="校验管理员权限有效性")
    parser.add_argument("--precheck", action="store_true", help="执行渠道与模型前置探活预检")
    parser.add_argument("--export-env", action="store_true", help="输出环境变量格式 (KEY=VAL)")
    parser.add_argument("--wrap-cmd", nargs=argparse.REMAINDER, help="解析并包装执行后续测试命令")

    args = parser.parse_args()

    # 安全检查 1：渠道号必须明确提供，严禁空缺
    if args.channel is None:
        print("[PRECHECK_ERROR] 缺少目标渠道号 (--channel / -c)！在未明确指定渠道号时，严禁盲目执行测试，请先向用户询问确认渠道号。", file=sys.stderr)
        sys.exit(10)

    try:
        admin_token = get_admin_token()
    except Exception as e:
        print(f"[PRECHECK_ERROR] {e}", file=sys.stderr)
        sys.exit(1)

    # 管理员鉴权探测
    if args.verify and args.url:
        ok, msg = verify_admin_privilege(args.url, admin_token)
        if not ok:
            print(f"[Privilege Error] {msg}", file=sys.stderr)
            sys.exit(2)
        print(f"[Privilege OK] {msg}", file=sys.stderr)

    # 预检模式处理 (--precheck)
    if args.precheck and args.url:
        print(f"[PRECHECK] 正在使用 PAT 令牌对渠道 [{args.channel}] 进行前置模型与连通性预检...")
        # 1. 查询渠道详情与模型列表
        ok, ch_info, msg = get_channel_details(args.url, admin_token, args.channel)
        if not ok:
            print(f"[PRECHECK_FAIL] 渠道详情获取失败: {msg}", file=sys.stderr)
            print("[PRECHECK_ACTION_REQUIRED] 无法获取渠道元数据，请向用户核实渠道号与平台网关地址！", file=sys.stderr)
            sys.exit(3)

        status_val = ch_info.get("status", 1)
        ch_name = ch_info.get("name", f"渠道_{args.channel}")
        models_str = ch_info.get("models", "")
        models_list = [m.strip() for m in models_str.split(",") if m.strip()]

        print(f"[PRECHECK_INFO] 渠道名称: {ch_name} (ID: {args.channel}) | 状态: {'启用' if status_val == 1 else '已禁用'}")
        print(f"[PRECHECK_INFO] 渠道配置模型列表 ({len(models_list)} 个): {', '.join(models_list)}")

        if status_val != 1:
            print(f"[PRECHECK_FAIL] 渠道 [{args.channel}] 当前处于已禁用状态，不可直接进行测试！", file=sys.stderr)
            sys.exit(4)

        # 2. 检查模型名称
        if not args.model:
            print("[PRECHECK_ACTION_REQUIRED] 未指定测试模型名称 (--model)！", file=sys.stderr)
            print("[PRECHECK_ACTION_REQUIRED] 严禁在模型名称未知时盲目测试。请从上方渠道模型列表中挑选，或在测试前向用户询问确认！", file=sys.stderr)
            sys.exit(5)

        # 3. 执行轻量单次调用探活
        print(f"[PRECHECK] 正在对模型 [{args.model}] 发起 1-token 轻量连通性探活...")
        probe_ok, probe_data, probe_msg = precheck_model_connectivity(
            args.url, admin_token, args.channel, args.model
        )
        if probe_ok:
            print(f"[PRECHECK_SUCCESS] 渠道 [{args.channel}] 模型 [{args.model}] 连通性预检通过！耗时: {probe_data['latency_ms']}ms, 状态码: {probe_data['status_code']}")
            if not args.wrap_cmd and not args.export_env:
                sys.exit(0)
        else:
            print(f"[PRECHECK_FAIL] 渠道 [{args.channel}] 模型 [{args.model}] 预检失败: {probe_msg}", file=sys.stderr)
            print(f"[PRECHECK_FAIL] 响应详情: {json.dumps(probe_data, ensure_ascii=False)}", file=sys.stderr)
            print("[PRECHECK_ACTION_REQUIRED] 渠道链路未调通，测试已自动拦截阻断！请排查上游配置或向用户确认该模型是否正常。", file=sys.stderr)
            sys.exit(6)

    # 包装执行前检查模型名
    if not args.model and (args.wrap_cmd or args.export_env):
        print("[PRECHECK_ERROR] 模型名称为空！必须明确指定模型名称后方可执行导出或包装测试命令。", file=sys.stderr)
        sys.exit(7)

    pinned_key = build_channel_pinned_key(admin_token, args.channel)

    if args.export_env:
        envs = export_test_env(args.channel, args.model, admin_token, args.url)
        for k, v in envs.items():
            print(f"{k}={v}")
        return

    if args.wrap_cmd:
        cmd_tokens = [
            resolve_placeholders(t, args.channel, args.model, admin_token, args.url)
            for t in args.wrap_cmd
        ]
        injected_env = os.environ.copy()
        injected_env.update(export_test_env(args.channel, args.model, admin_token, args.url))
        import subprocess
        sys.exit(subprocess.call(cmd_tokens, env=injected_env))

    # 默认打印拼接后的 Key
    print(pinned_key)


if __name__ == "__main__":
    main()
