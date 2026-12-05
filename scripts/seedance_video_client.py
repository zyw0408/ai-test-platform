#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""品度云视频站点 doubao-seedance 稳定调用客户端（参考实现 / 探针）。

用途
    video.pinducloud.com.cn 上 seedance 系列出片的「一次成功」标准流程：
        上传私有资产 -> 轮询 Active -> 额外余量 -> 提交 /v1/videos -> 轮询 -> 下载 content

为什么需要这个脚本
    直接用 assetId 出片会遇到两类确定性失败：
      1) 409 private_asset_mapping_pending
         资产平台侧已 ACTIVE，但「该资产 ↔ 本次请求被分发到的上游账号」的映射还在同步中。
         窗口实测 7~19s，窗口内每次都 409，过去后同一 asset 立刻 200。
      2) 400 invalid_reference_image_url
         引用私有资产必须写成 asset://asset-xxxx，写裸 assetId 会失败，且响应带
         reconciliation_required:true（已预扣、需人工对账）。

凭据（全部从环境变量 / 注册表 HKCU\\Environment 读取，禁止硬编码）
    PINDU_VIDEO_BASE_URL   例如 https://video.pinducloud.com.cn
    PINDU_VIDEO_KEY        模型 Key，只用于 /v1/videos*
    PINDU_VIDEO_PAT        个人访问令牌，只用于 /api/user/seedance/*
    注意：两者不可互换。KEY 调资产接口 -> 401 ACCESS_TOKEN_LEGACY_RETIRED；
          PAT 调生成接口 -> 401/403。

用法
    python scripts/seedance_video_client.py --model doubao-seedance-2-0-fast \
        --prompt "a red cup rotating" --image ./ref.png --seconds 4 --out ./out.mp4

    仅复用已就绪资产（不重新上传）：
    python scripts/seedance_video_client.py --model doubao-seedance-2-0-mini \
        --prompt "..." --asset-id asset-20261110151337-loojr

    纯文生视频（无图）：
    python scripts/seedance_video_client.py --model doubao-seedance-2-0-fast --prompt "..."
"""

from __future__ import annotations

import argparse
import io
import json
import os
import ssl
import struct
import sys
import time
import urllib.error
import urllib.request
import uuid
import zlib
from typing import Any

# ---------------------------------------------------------------- 凭据装载

_ENV_NAMES = ("PINDU_VIDEO_BASE_URL", "PINDU_VIDEO_KEY", "PINDU_VIDEO_PAT")


def _read_env(name: str) -> str:
    """先读进程环境变量，Windows 下回退到注册表 HKCU\\Environment。"""
    value = os.environ.get(name, "")
    if value:
        return value
    if sys.platform == "win32":
        import winreg

        try:
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, "Environment") as key:
                return winreg.QueryValueEx(key, name)[0]
        except OSError:
            return ""
    return ""


def _clean(value: str) -> str:
    """工作区环境变量常以尖括号包裹占位，必须剥掉，否则 401 Invalid token。"""
    value = (value or "").strip()
    if value.startswith("<") and value.endswith(">"):
        return value[1:-1].strip()
    return value


def load_credentials() -> tuple[str, str, str]:
    base, key, pat = (_clean(_read_env(n)) for n in _ENV_NAMES)
    missing = [
        n
        for n, v in zip(_ENV_NAMES, (base, key, pat))
        if not v
    ]
    if missing:
        raise SystemExit("缺少环境变量：" + ", ".join(missing))
    return base.rstrip("/"), key, pat


# ---------------------------------------------------------------- HTTP 基础

_CTX = ssl.create_default_context()


def _request(
    url: str,
    *,
    token: str,
    method: str = "GET",
    json_body: dict[str, Any] | None = None,
    raw_body: bytes | None = None,
    content_type: str | None = None,
    timeout: float = 90,
) -> tuple[int, bytes]:
    headers = {"Accept": "application/json", "Authorization": "Bearer " + token}
    data = None
    if raw_body is not None:
        data = raw_body
        headers["Content-Type"] = content_type or "application/octet-stream"
    elif json_body is not None:
        data = json.dumps(json_body).encode()
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout, context=_CTX) as resp:
            return resp.status, resp.read()
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read()


def _json(status: int, body: bytes) -> dict[str, Any]:
    try:
        return json.loads(body.decode("utf-8", "replace"))
    except json.JSONDecodeError:
        return {"_http_status": status, "_raw": body[:400].decode("utf-8", "replace")}


def _error_code(payload: dict[str, Any]) -> str:
    err = payload.get("error")
    if isinstance(err, dict):
        return str(err.get("code") or "")
    return str(payload.get("code") or "")


def _error_message(payload: dict[str, Any]) -> str:
    err = payload.get("error")
    if isinstance(err, dict):
        return str(err.get("message") or "")
    return str(payload.get("message") or "")


# ---------------------------------------------------------------- 生成 1x1 探针图

def _solid_png(size: int, rgb: tuple[int, int, int]) -> bytes:
    raw = b"".join(b"\x00" + bytes(rgb) * size for _ in range(size))

    def chunk(tag: bytes, data: bytes) -> bytes:
        body = tag + data
        return struct.pack(">I", len(data)) + body + struct.pack(">I", zlib.crc32(body) & 0xFFFFFFFF)

    header = struct.pack(">IIBBBBB", size, size, 8, 2, 0, 0, 0)
    return (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", header)
        + chunk(b"IDAT", zlib.compress(raw))
        + chunk(b"IEND", b"")
    )


# ---------------------------------------------------------------- 资产流程

def ensure_group(base: str, pat: str, name: str | None = None) -> str:
    """返回一个可上传的 group_id（形如 group-2026...-xxxxx，不是数字主键）。"""
    status, body = _request(base + "/api/user/seedance/asset-groups", token=pat, timeout=30)
    payload = _json(status, body)
    for item in payload.get("data") or []:
        if item.get("group_id"):
            return str(item["group_id"])
    status, body = _request(
        base + "/api/user/seedance/asset-groups",
        token=pat,
        method="POST",
        json_body={"name": name or ("dsh-" + uuid.uuid4().hex[:8])},
        timeout=30,
    )
    payload = _json(status, body)
    group_id = (payload.get("data") or {}).get("group_id")
    if not group_id:
        raise SystemExit(f"建资产分组失败: {status} {payload}")
    return str(group_id)


def upload_asset(
    base: str,
    pat: str,
    group_id: str,
    file_path: str | None = None,
    name: str | None = None,
    retries: int = 5,
) -> dict[str, Any]:
    """上传资产。平台偶发 'Asset service is temporarily unavailable'，必须重试。"""
    if file_path:
        content = open(file_path, "rb").read()
        filename = os.path.basename(file_path)
    else:
        content = _solid_png(384, (200, 80, 60))
        filename = "probe.png"

    last = ""
    for attempt in range(retries):
        boundary = "----dsh" + uuid.uuid4().hex
        buf = io.BytesIO()
        buf.write(f'--{boundary}\r\nContent-Disposition: form-data; name="group_id"\r\n\r\n{group_id}\r\n'.encode())
        buf.write(
            (
                f'--{boundary}\r\nContent-Disposition: form-data; name="name"\r\n\r\n'
                f'{name or "asset-" + uuid.uuid4().hex[:8]}\r\n'
            ).encode()
        )
        buf.write(
            (
                f'--{boundary}\r\nContent-Disposition: form-data; name="file"; filename="{filename}"\r\n'
                "Content-Type: image/png\r\n\r\n"
            ).encode()
        )
        buf.write(content)
        buf.write(f"\r\n--{boundary}--\r\n".encode())

        status, body = _request(
            base + "/api/user/seedance/assets/upload",
            token=pat,
            method="POST",
            raw_body=buf.getvalue(),
            content_type=f"multipart/form-data; boundary={boundary}",
            timeout=600,
        )
        payload = _json(status, body)
        if payload.get("data", {}).get("asset_id"):
            return payload["data"]
        last = f"{status} {payload.get('message') or payload}"
        time.sleep(min(30, 5 * (attempt + 1)))
    raise SystemExit(f"资产上传失败（已重试 {retries} 次）: {last}")


def wait_asset_active(base: str, pat: str, asset_id: str, timeout: float = 180) -> float:
    """轮询资产到 Active，返回耗时秒数。"""
    start = time.time()
    while time.time() - start < timeout:
        status, body = _request(
            base + "/api/user/seedance/assets?page=1&page_size=50", token=pat, timeout=30
        )
        for item in _json(status, body).get("data") or []:
            if item.get("asset_id") != asset_id:
                continue
            state = item.get("status")
            if state == "Active":
                return time.time() - start
            if state in ("Failed", "Deleting"):
                raise SystemExit(f"资产进入 {state}: {item.get('error_message')}")
        time.sleep(1.5)
    raise SystemExit(f"资产 {asset_id} 在 {timeout}s 内未 Active")


# ---------------------------------------------------------------- 视频流程

#: 服务端校验边界（实测自网关 400 报文）
DURATION_MIN, DURATION_MAX = 4, 15
RESOLUTIONS = ("480p", "720p")
RATIOS = ("adaptive", "21:9", "16:9", "4:3", "1:1", "3:4", "9:16")


def submit_video(
    base: str,
    key: str,
    model: str,
    prompt: str,
    *,
    image_ref: str | None = None,
    seconds: int | str = 4,
    resolution: str | None = None,
    ratio: str | None = None,
    retries: int = 8,
) -> str:
    """提交视频任务；对 409（资产映射同步中）做指数退避重试。"""
    payload: dict[str, Any] = {"model": model, "prompt": prompt, "seconds": str(seconds)}
    if image_ref:
        # 关键：私有资产必须带 asset:// 前缀，裸 id 会 400 并触发预扣对账
        payload["image"] = image_ref
    if resolution:
        payload["resolution"] = resolution
    if ratio:
        payload["ratio"] = ratio

    delay = 1.0
    for attempt in range(retries):
        status, body = _request(base + "/v1/videos", token=key, method="POST", json_body=payload)
        data = _json(status, body)
        if status == 200 and data.get("id"):
            return str(data["id"])
        code = _error_code(data)
        if status == 409 or code in ("request_conflict", "private_asset_mapping_pending"):
            print(f"  409 资产映射同步中，{delay:.0f}s 后重试（第 {attempt + 1}/{retries} 次）")
            time.sleep(delay)
            delay = min(delay * 2, 30)
            continue
        raise SystemExit(f"提交失败 {status} {code}: {_error_message(data)[:300]}")
    raise SystemExit("重试耗尽仍 409：资产映射同步超时，请改用预热过的 asset")


def wait_video(base: str, key: str, task_id: str, timeout: float = 900) -> dict[str, Any]:
    start = time.time()
    while time.time() - start < timeout:
        status, body = _request(base + "/v1/videos/" + task_id, token=key, timeout=60)
        data = _json(status, body)
        if data.get("status") in ("completed", "failed"):
            return data
        time.sleep(5)
    raise SystemExit(f"任务 {task_id} 超时未完成")


def download_content(base: str, key: str, task_id: str, out_path: str) -> int:
    status, body = _request(base + "/v1/videos/" + task_id + "/content", token=key, timeout=300)
    if status != 200:
        raise SystemExit(f"下载失败 {status}: {body[:200]}")
    with open(out_path, "wb") as fh:
        fh.write(body)
    return len(body)


# ---------------------------------------------------------------- CLI

def main() -> int:
    parser = argparse.ArgumentParser(description="品度云 seedance 稳定出片客户端")
    parser.add_argument("--model", default="doubao-seedance-2-0-fast")
    parser.add_argument("--prompt", required=True)
    parser.add_argument("--image", help="本地参考图路径（会先上传为私有资产）")
    parser.add_argument("--asset-id", help="复用已就绪资产 asset-xxxx，跳过上传")
    parser.add_argument("--public-image", help="公网图片 URL（不走私有资产，无需等待同步）")
    parser.add_argument("--group-name", help="资产分组名，缺省复用/新建")
    parser.add_argument("--seconds", default="4")
    parser.add_argument("--resolution", choices=RESOLUTIONS)
    parser.add_argument("--ratio", choices=RATIOS)
    parser.add_argument("--margin", type=float, default=8.0, help="Active 后额外等待秒数")
    parser.add_argument("--out", default="out.mp4")
    args = parser.parse_args()

    base, key, pat = load_credentials()

    image_ref = args.public_image
    if args.asset_id:
        image_ref = "asset://" + args.asset_id
        print(f"复用资产 {args.asset_id}")
    elif args.image:
        group_id = ensure_group(base, pat, args.group_name)
        print(f"资产分组 {group_id}")
        info = upload_asset(base, pat, group_id, args.image)
        asset_id = info["asset_id"]
        print(f"已上传 {asset_id}（{info.get('status')}）")
        elapsed = wait_asset_active(base, pat, asset_id)
        print(f"Active 用时 {elapsed:.1f}s，再等 {args.margin:.0f}s 余量（映射同步窗口）")
        time.sleep(args.margin)
        image_ref = "asset://" + asset_id

    print(f"提交 {args.model} ...")
    task_id = submit_video(
        base,
        key,
        args.model,
        args.prompt,
        image_ref=image_ref,
        seconds=args.seconds,
        resolution=args.resolution,
        ratio=args.ratio,
    )
    print(f"任务 {task_id}，轮询中 ...")
    final = wait_video(base, key, task_id)
    print(
        "状态 {status} ratio={ratio} resolution={resolution} duration={duration} usage={usage}".format(
            status=final.get("status"),
            ratio=final.get("ratio"),
            resolution=final.get("resolution"),
            duration=final.get("duration"),
            usage=final.get("usage"),
        )
    )
    if final.get("status") != "completed":
        print(json.dumps(final, ensure_ascii=False)[:600])
        return 1
    size = download_content(base, key, task_id, args.out)
    print(f"已保存 {args.out}（{size} 字节）")
    return 0


if __name__ == "__main__":
    sys.exit(main())
