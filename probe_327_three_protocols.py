#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
渠道 327 三种协议流式结构完整捕获与对比探针脚本
覆盖三种协议：
1. OpenAI Chat Completions 协议 (/v1/chat/completions)
2. Anthropic Claude Messages 协议 (/v1/messages)
3. OpenAI Responses API 协议 (/v1/responses)
"""

import os
import sys
import json
import time
import urllib.request
import urllib.error
from typing import Dict, Any, List

def get_pinned_key(channel_id: int = 327) -> str:
    key = (
        os.getenv("NEWAPI_ADMIN_KEY")
        or os.getenv("NEWAPI_ADMIN_TOKEN")
        or os.getenv("NEWAPI_KEY")
        or os.getenv("API_KEY")
    )
    if not key and sys.platform == "win32":
        try:
            import winreg
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Environment") as k:
                val, _ = winreg.QueryValueEx(k, "NEWAPI_ADMIN_KEY")
                if val:
                    key = val
        except Exception:
            pass
    if not key:
        raise ValueError("无法获取有效的管理员密钥！请设置 NEWAPI_ADMIN_KEY。")
    
    parts = key.strip().split("-")
    if len(parts) > 1 and parts[-1].isdigit():
        base = "-".join(parts[:-1])
    else:
        base = key.strip()
    return f"{base}-{channel_id}"

def mask_key(k: str) -> str:
    if len(k) <= 12:
        return "***"
    return f"{k[:7]}...{k[-8:]}"

def test_openai_chat_completions(base_url: str, key: str) -> Dict[str, Any]:
    url = f"{base_url.rstrip('/')}/v1/chat/completions"
    payload = {
        "model": "kimi-k3",
        "messages": [{"role": "user", "content": "1+1等于几？用一句话回答。"}],
        "stream": True,
        "max_tokens": 100
    }
    headers = {
        "Authorization": f"Bearer {key}",
        "Content-Type": "application/json"
    }
    
    t0 = time.time()
    result = {
        "protocol": "OpenAI Chat Completions",
        "endpoint": "/v1/chat/completions",
        "status_code": None,
        "ttft_sec": None,
        "total_time_sec": 0,
        "events_count": 0,
        "raw_samples": [],
        "reasoning_sample": "",
        "content_sample": "",
        "has_done": False,
        "success": False,
        "error": None
    }
    
    req = urllib.request.Request(url, data=json.dumps(payload).encode("utf-8"), headers=headers, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            result["status_code"] = resp.status
            while True:
                line = resp.readline()
                if not line:
                    break
                line_str = line.decode("utf-8", errors="ignore").strip()
                if not line_str:
                    continue
                
                if result["ttft_sec"] is None:
                    result["ttft_sec"] = round(time.time() - t0, 3)
                
                if line_str.startswith("data:"):
                    result["events_count"] += 1
                    data_str = line_str[5:].strip()
                    if data_str == "[DONE]":
                        result["has_done"] = True
                        if len(result["raw_samples"]) < 6:
                            result["raw_samples"].append(line_str)
                        continue
                    
                    try:
                        chunk = json.loads(data_str)
                        if len(result["raw_samples"]) < 5:
                            result["raw_samples"].append(data_str)
                        choices = chunk.get("choices", [])
                        if choices:
                            delta = choices[0].get("delta", {})
                            rc = delta.get("reasoning_content")
                            c = delta.get("content")
                            if rc and len(result["reasoning_sample"]) < 100:
                                result["reasoning_sample"] += rc
                            if c and len(result["content_sample"]) < 100:
                                result["content_sample"] += c
                    except Exception:
                        pass
            result["total_time_sec"] = round(time.time() - t0, 3)
            result["success"] = True
    except urllib.error.HTTPError as e:
        result["status_code"] = e.code
        result["error"] = e.read().decode("utf-8")
        result["total_time_sec"] = round(time.time() - t0, 3)
    except Exception as e:
        result["error"] = str(e)
        result["total_time_sec"] = round(time.time() - t0, 3)
    return result

def test_anthropic_messages(base_url: str, key: str) -> Dict[str, Any]:
    url = f"{base_url.rstrip('/')}/v1/messages"
    payload = {
        "model": "kimi-k3",
        "messages": [{"role": "user", "content": "1+1等于几？用一句话回答。"}],
        "max_tokens": 100,
        "stream": True
    }
    headers = {
        "x-api-key": key,
        "anthropic-version": "2023-06-01",
        "Content-Type": "application/json"
    }
    
    t0 = time.time()
    result = {
        "protocol": "Anthropic Claude Messages",
        "endpoint": "/v1/messages",
        "status_code": None,
        "ttft_sec": None,
        "total_time_sec": 0,
        "events_count": 0,
        "event_types": [],
        "raw_samples": [],
        "thinking_sample": "",
        "text_sample": "",
        "has_message_stop": False,
        "success": False,
        "error": None
    }
    
    req = urllib.request.Request(url, data=json.dumps(payload).encode("utf-8"), headers=headers, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            result["status_code"] = resp.status
            current_event = None
            while True:
                line = resp.readline()
                if not line:
                    break
                line_str = line.decode("utf-8", errors="ignore").strip()
                if not line_str:
                    continue
                
                if result["ttft_sec"] is None:
                    result["ttft_sec"] = round(time.time() - t0, 3)
                
                if line_str.startswith("event:"):
                    current_event = line_str.split(":", 1)[1].strip()
                    if current_event not in result["event_types"]:
                        result["event_types"].append(current_event)
                    if current_event == "message_stop":
                        result["has_message_stop"] = True
                elif line_str.startswith("data:"):
                    result["events_count"] += 1
                    data_str = line_str[5:].strip()
                    if len(result["raw_samples"]) < 6:
                        result["raw_samples"].append(f"event: {current_event} | data: {data_str}")
                    try:
                        chunk = json.loads(data_str)
                        ev_type = chunk.get("type")
                        if ev_type == "content_block_delta":
                            delta = chunk.get("delta", {})
                            if delta.get("type") == "thinking_delta":
                                th = delta.get("thinking", "")
                                if len(result["thinking_sample"]) < 100:
                                    result["thinking_sample"] += th
                            elif delta.get("type") == "text_delta":
                                txt = delta.get("text", "")
                                if len(result["text_sample"]) < 100:
                                    result["text_sample"] += txt
                    except Exception:
                        pass
            result["total_time_sec"] = round(time.time() - t0, 3)
            result["success"] = True
    except urllib.error.HTTPError as e:
        result["status_code"] = e.code
        result["error"] = e.read().decode("utf-8")
        result["total_time_sec"] = round(time.time() - t0, 3)
    except Exception as e:
        result["error"] = str(e)
        result["total_time_sec"] = round(time.time() - t0, 3)
    return result

def test_openai_responses(base_url: str, key: str) -> Dict[str, Any]:
    url = f"{base_url.rstrip('/')}/v1/responses"
    payload = {
        "model": "kimi-k3",
        "input": "1+1等于几？用一句话回答。",
        "stream": True
    }
    headers = {
        "Authorization": f"Bearer {key}",
        "Content-Type": "application/json"
    }
    
    t0 = time.time()
    result = {
        "protocol": "OpenAI Responses API",
        "endpoint": "/v1/responses",
        "status_code": None,
        "ttft_sec": None,
        "total_time_sec": 0,
        "events_count": 0,
        "event_types": [],
        "raw_samples": [],
        "reasoning_sample": "",
        "text_sample": "",
        "has_response_done": False,
        "success": False,
        "error": None
    }
    
    req = urllib.request.Request(url, data=json.dumps(payload).encode("utf-8"), headers=headers, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            result["status_code"] = resp.status
            current_event = None
            while True:
                line = resp.readline()
                if not line:
                    break
                line_str = line.decode("utf-8", errors="ignore").strip()
                if not line_str:
                    continue
                
                if result["ttft_sec"] is None:
                    result["ttft_sec"] = round(time.time() - t0, 3)
                
                if line_str.startswith("event:"):
                    current_event = line_str.split(":", 1)[1].strip()
                    if current_event not in result["event_types"]:
                        result["event_types"].append(current_event)
                    if current_event == "response.done":
                        result["has_response_done"] = True
                elif line_str.startswith("data:"):
                    result["events_count"] += 1
                    data_str = line_str[5:].strip()
                    if len(result["raw_samples"]) < 6:
                        result["raw_samples"].append(f"event: {current_event} | data: {data_str}")
                    try:
                        chunk = json.loads(data_str)
                        ev_type = chunk.get("type")
                        if ev_type == "response.reasoning_summary_text.delta":
                            d = chunk.get("delta", "")
                            if len(result["reasoning_sample"]) < 100:
                                result["reasoning_sample"] += d
                        elif ev_type == "response.output_item.delta" or ev_type == "response.text.delta":
                            d = chunk.get("delta", "")
                            if len(result["text_sample"]) < 100:
                                result["text_sample"] += d
                    except Exception:
                        pass
            result["total_time_sec"] = round(time.time() - t0, 3)
            result["success"] = True
    except urllib.error.HTTPError as e:
        result["status_code"] = e.code
        result["error"] = e.read().decode("utf-8")
        result["total_time_sec"] = round(time.time() - t0, 3)
    except Exception as e:
        result["error"] = str(e)
        result["total_time_sec"] = round(time.time() - t0, 3)
    return result

def main():
    base_url = "https://pinducloud.com.cn"
    channel_id = 327
    pinned_key = get_pinned_key(channel_id)
    
    print("=" * 70)
    print(f"渠道 {channel_id} (shuyan_kimi-k3_all-pro) 三种协议流式结构深度捕获")
    print(f"网关基准地址: {base_url}")
    print(f"特权直连凭据 (脱敏): {mask_key(pinned_key)}")
    print("=" * 70)
    
    report = {}
    
    print("\n[1/3] 测试 OpenAI Chat Completions 协议 (/v1/chat/completions)...")
    r1 = test_openai_chat_completions(base_url, pinned_key)
    report["openai_chat_completions"] = r1
    print(f" -> 状态码: {r1['status_code']}, TTFT: {r1['ttft_sec']}s, 耗时: {r1['total_time_sec']}s, Chunks: {r1['events_count']}, [DONE]: {r1['has_done']}")
    
    print("\n[2/3] 测试 Anthropic Claude Messages 协议 (/v1/messages)...")
    r2 = test_anthropic_messages(base_url, pinned_key)
    report["anthropic_messages"] = r2
    print(f" -> 状态码: {r2['status_code']}, TTFT: {r2['ttft_sec']}s, 耗时: {r2['total_time_sec']}s, Events: {r2['events_count']}, 事件列表: {r2['event_types']}")
    
    print("\n[3/3] 测试 OpenAI Responses 协议 (/v1/responses)...")
    r3 = test_openai_responses(base_url, pinned_key)
    report["openai_responses"] = r3
    print(f" -> 状态码: {r3['status_code']}, TTFT: {r3['ttft_sec']}s, 耗时: {r3['total_time_sec']}s, Events: {r3['events_count']}, 事件列表: {r3['event_types']}")
    
    report_file = "channel_327_three_protocols_stream_report.json"
    with open(report_file, "w", encoding="utf-8") as f:
        json.dump(report, f, ensure_ascii=False, indent=2)
    print(f"\n完整结构测试报告已保存至: {report_file}")

if __name__ == "__main__":
    main()
