#!/usr/bin/env python3
# -*- coding: utf-8 -*-
r"""
多站点凭据统一解析模块（国内站 / 国外站 / video站）

命名规范（每个站点两个值）：
    PINDU_<SITE>_PAT      管理员 PAT（控制台 /api/* 管理接口用，Bearer 鉴权）
    PINDU_<SITE>_TOKEN    测试令牌（sk- 开头，/v1/* 推理接口用）
    PINDU_<SITE>_BASE_URL 站点根地址（可选，缺省用内置默认值）

SITE 取值：CN / GLOBAL / VIDEO

解析优先级：
    1. 进程环境变量
    2. Windows 注册表 HKCU\Environment（用户级持久变量）
    3. 仓库内 .secrets/sites.env（KEY=VALUE，已被 .gitignore 覆盖）
    4. 仅 CN 站：回落到历史变量名 NEWAPI_ADMIN_ACCESS_TOKEN / NEWAPI_ADMIN_KEY / PINDU_PAT / NEWAPI_KEY

用法：
    from site_creds import resolve, base_url, SITES
    pat = resolve("cn", "pat")
    url = base_url("video")
"""
from __future__ import annotations

import os
import sys
import pathlib
from typing import Optional

# site key -> 元数据
SITES = {
    "cn": {
        "label": "国内站",
        "prefix": "PINDU_CN",
        "base": "http://www.pinducloud.com.cn",
        "aliases": ["cn", "www", "pinducloud", "domestic"],
    },
    "global": {
        "label": "国外站",
        "prefix": "PINDU_GLOBAL",
        "base": "https://pinducloud.cc",
        "aliases": ["global", "overseas", "intl", "cc"],
    },
    "video": {
        "label": "video站",
        "prefix": "PINDU_VIDEO",
        "base": "https://video.pinducloud.com.cn",
        "aliases": ["video", "vid"],
    },
}

# kind -> 变量名后缀
KINDS = {"pat": "PAT", "token": "TOKEN"}

# 历史变量名（仅 cn 站回落）
LEGACY_CN = ["NEWAPI_ADMIN_ACCESS_TOKEN", "NEWAPI_ADMIN_KEY", "PINDU_PAT", "NEWAPI_KEY"]
# video 站历史别名（PINDU_VIDEO_KEY 曾被用来存测试令牌）
LEGACY_SUFFIX = {"video": {"token": ["KEY"]}}

_SECRETS_FILE = pathlib.Path(__file__).resolve().parent.parent / ".secrets" / "sites.env"


def normalize_site(site: str) -> str:
    """把站点别名归一成标准 key（cn / global / video）"""
    s = (site or "").strip().lower()
    if not s:
        raise ValueError("站点标识不能为空，可选：cn / global / video")
    for key, meta in SITES.items():
        if s == key or s in meta["aliases"]:
            return key
    raise ValueError(f"未知站点 {site!r}，可选：cn / global / video")


def _from_registry(name: str) -> Optional[str]:
    """Windows 注册表 HKCU\\Environment 读取"""
    if sys.platform != "win32":
        return None
    try:
        import winreg
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Environment") as k:
            try:
                val, _ = winreg.QueryValueEx(k, name)
                return val.strip() if isinstance(val, str) and val.strip() else None
            except OSError:
                return None
    except Exception:
        return None


_secrets_cache: Optional[dict] = None


def _from_secrets_file(name: str) -> Optional[str]:
    """从 .secrets/sites.env 读取（KEY=VALUE，忽略 # 注释与空行）"""
    global _secrets_cache
    if _secrets_cache is None:
        _secrets_cache = {}
        try:
            for line in _SECRETS_FILE.read_text(encoding="utf-8").splitlines():
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                k, v = line.split("=", 1)
                _secrets_cache[k.strip()] = v.strip()
        except FileNotFoundError:
            pass
    return _secrets_cache.get(name) or None


def _clean(val: Optional[str]) -> Optional[str]:
    r"""
    清洗凭据值：剥离复制模板时误带的尖括号占位符 <...>、包裹引号与空白。

    常见误输入：
        <国内站PAT>            -> 国内站PAT
        "<sk-xxxxxx>"          -> sk-xxxxxx
        '  sk-xxxxxx  '        -> sk-xxxxxx
    """
    if not val:
        return None
    s = val.strip()
    # 反复剥除外层引号与尖括号（顺序可能任意：<"..."> / "<...>"）
    for _ in range(4):
        before = s
        s = s.strip()
        if len(s) >= 2 and s[0] == "<" and s[-1] == ">":
            s = s[1:-1]
        if len(s) >= 2 and s[0] == s[-1] and s[0] in ("'", '"'):
            s = s[1:-1]
        if s == before:
            break
    s = s.strip()
    # 清洗后若不含任何字母数字（例如只剩一个引号），视为未配置
    if not any(c.isalnum() for c in s):
        return None
    return s or None


def _lookup(name: str) -> Optional[str]:
    """按优先级查找单个变量"""
    raw = (
        (os.getenv(name) or "").strip() or None
        or _from_registry(name)
        or _from_secrets_file(name)
    )
    return _clean(raw)


def resolve(site: str, kind: str) -> Optional[str]:
    """
    取某站点的某类凭据。

    :param site: cn / global / video（或别名）
    :param kind: pat（管理员 PAT） / token（测试令牌）
    :return: 凭据字符串；未配置返回 None
    """
    key = normalize_site(site)
    k = (kind or "").strip().lower()
    if k not in KINDS:
        raise ValueError(f"未知凭据类型 {kind!r}，可选：pat / token")

    prefix = SITES[key]["prefix"]
    candidates = [f"{prefix}_{KINDS[k]}"]

    # 历史别名
    for suffix in LEGACY_SUFFIX.get(key, {}).get(k, []):
        candidates.append(f"{prefix}_{suffix}")

    # CN 站回落历史全局变量
    if key == "cn":
        candidates.extend(LEGACY_CN)

    for name in candidates:
        val = _lookup(name)
        if val:
            return val
    return None


def require(site: str, kind: str) -> str:
    """同 resolve，但未配置时抛带提示的异常"""
    val = resolve(site, kind)
    if not val:
        key = normalize_site(site)
        prefix = SITES[key]["prefix"]
        raise ValueError(
            f"未配置 {SITES[key]['label']} 的{'管理员 PAT' if kind.lower() == 'pat' else '测试令牌'}，"
            f"请设置环境变量 {prefix}_{KINDS[kind.lower()]}"
        )
    return val


def base_url(site: str) -> str:
    """取站点根地址（环境变量优先，其次内置默认值）"""
    key = normalize_site(site)
    prefix = SITES[key]["prefix"]
    return (_lookup(f"{prefix}_BASE_URL") or SITES[key]["base"]).rstrip("/")


def describe(site: str) -> str:
    """生成一行脱敏的配置摘要，便于自检打印"""
    key = normalize_site(site)
    meta = SITES[key]
    pat = resolve(key, "pat")
    tok = resolve(key, "token")

    def mask(v: Optional[str]) -> str:
        if not v:
            return "未配置"
        return f"已配置(len={len(v)}, {v[:4]}…)"

    return (
        f"{meta['label']:<8} {base_url(key):<34} "
        f"PAT={mask(pat):<24} TOKEN={mask(tok)}"
    )


def dump_all() -> str:
    """三站配置概览（脱敏）"""
    return "\n".join(describe(s) for s in SITES)


if __name__ == "__main__":
    import argparse

    ap = argparse.ArgumentParser(description="三站点凭据自检（脱敏输出）")
    ap.add_argument("--site", help="cn / global / video，缺省打印三站概览")
    ap.add_argument("--kind", choices=["pat", "token"], help="只取某一类凭据并输出原文（谨慎）")
    args = ap.parse_args()

    if args.kind:
        val = resolve(args.site or "cn", args.kind)
        print(val or "")
    elif args.site:
        print(describe(args.site))
    else:
        print(dump_all())
