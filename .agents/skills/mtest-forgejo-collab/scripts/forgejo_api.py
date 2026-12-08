#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""mtest Forgejo 协同开发 API 客户端（Windows 可用，纯标准库 + certifi）。

凭据来源优先级：
  1) 环境变量 FORGEJO_TOKEN / FORGEJO_USER / FORGEJO_URL
  2) --env-file 指定的 env 文件（默认 .secrets/forgejo.env）

纪律：任何输出都不得回显令牌。仅打印掩码后 4 位。

用法：
  python forgejo_api.py verify
  python forgejo_api.py whoami
  python forgejo_api.py scopes
  python forgejo_api.py get  /repos/mtest/admission-baselines
  python forgejo_api.py repos
  python forgejo_api.py branches mtest/admission-baselines
  python forgejo_api.py issues   mtest/admission-baselines
  python forgejo_api.py pulls    mtest/admission-baselines
  python forgejo_api.py pr-create mtest/admission-baselines --head zhangyaowen/topic --base main --title T
  python forgejo_api.py issue-create mtest/admission-baselines --title T --body B
  python forgejo_api.py repo-create <name> [--public]
  python forgejo_api.py repo-delete <name>
"""

from __future__ import annotations

import argparse
import json
import os
import re
import ssl
import sys
import urllib.error
import urllib.request
from pathlib import Path

DEFAULT_ENV_FILE = Path(".secrets/forgejo.env")
REQUIRED = ("FORGEJO_URL", "FORGEJO_USER", "FORGEJO_TOKEN")


# ---------------------------------------------------------------- 凭据装载
def _parse_env_file(path: Path) -> dict:
    out: dict[str, str] = {}
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        m = re.match(r'^(?:export\s+)?([A-Za-z_][A-Za-z0-9_]*)="?(.*?)"?$', line)
        if m:
            out[m.group(1)] = m.group(2)
    return out


def load_creds(env_file: str | Path | None = None) -> dict:
    """装载凭据。环境变量优先，其次 env 文件。返回含 _source 的字典。"""
    creds: dict[str, str] = {}
    source = "env"

    env_path = Path(env_file) if env_file else DEFAULT_ENV_FILE
    if not env_path.is_absolute():
        env_path = Path.cwd() / env_path
    if env_path.is_file():
        creds.update(_parse_env_file(env_path))
        source = str(env_path)

    for key in ("FORGEJO_URL", "FORGEJO_USER", "FORGEJO_TOKEN",
                "FORGEJO_API_BASE", "FORGEJO_ORG"):
        val = os.environ.get(key)
        if val:
            creds[key] = val
            source = "env" if source == str(env_path) else source

    missing = [k for k in REQUIRED if not creds.get(k)]
    if missing:
        raise SystemExit(f"MISSING {','.join(missing)}（查过环境变量与 {env_path}）")

    creds.setdefault("FORGEJO_API_BASE", creds["FORGEJO_URL"].rstrip("/") + "/api/v1")
    creds.setdefault("FORGEJO_ORG", "mtest")
    creds["_source"] = source
    return creds


def mask(token: str) -> str:
    return "***" + token[-4:] if len(token) > 4 else "***"


# ---------------------------------------------------------------- HTTP
def _ctx() -> ssl.SSLContext:
    try:
        import certifi
        return ssl.create_default_context(cafile=certifi.where())
    except Exception:
        return ssl.create_default_context()


class Client:
    def __init__(self, creds: dict):
        self.api = creds["FORGEJO_API_BASE"].rstrip("/")
        self.user = creds["FORGEJO_USER"]
        self.token = creds["FORGEJO_TOKEN"]
        self.ctx = _ctx()

    def call(self, path: str, method: str = "GET", body: dict | None = None,
             raw: bool = False):
        url = path if path.startswith("http") else self.api + path
        headers = {
            "Authorization": "token " + self.token,   # 历史写法，前缀必须有
            "Accept": "application/json",
            "User-Agent": "dsh-mtest-forgejo-collab/1.0",
        }
        data = None
        if body is not None:
            data = json.dumps(body).encode("utf-8")
            headers["Content-Type"] = "application/json"
        req = urllib.request.Request(url, data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=30, context=self.ctx) as r:
                payload = r.read()
                return r.status, dict(r.headers), payload
        except urllib.error.HTTPError as e:
            return e.code, dict(e.headers), e.read()
        except Exception as e:  # 网络/DNS 类
            return -1, {}, str(e).encode()

    def json_call(self, path: str, method: str = "GET", body: dict | None = None):
        status, headers, payload = self.call(path, method, body)
        try:
            parsed = json.loads(payload.decode("utf-8")) if payload else None
        except Exception:
            parsed = payload.decode("utf-8", "replace")[:400]
        return status, headers, parsed


# ---------------------------------------------------------------- 三段验证
def cmd_verify(c: Client, creds: dict) -> int:
    print(f"CREDS=ready user={creds['FORGEJO_USER']} token={mask(creds['FORGEJO_TOKEN'])}"
          f" source={creds['_source']}")
    ok = True

    # ① 实例可达（匿名）
    req = urllib.request.Request(c.api + "/version", headers={"User-Agent": "dsh/1.0"})
    try:
        with urllib.request.urlopen(req, timeout=20, context=c.ctx) as r:
            v = json.loads(r.read().decode())
        print(f"[1/3] VERSION={r.status} {v.get('version','')}")
        ok &= r.status == 200
    except Exception as e:
        print(f"[1/3] VERSION=FAIL {e}")
        return 1

    # ② 令牌有效且身份一致
    status, _, who = c.json_call("/user")
    if status != 200 or not isinstance(who, dict):
        print(f"[2/3] USER={status} {who}")
        return 1
    match = who.get("login") == creds["FORGEJO_USER"]
    print(f"[2/3] LOGIN={who.get('login')} MATCH={match} id={who.get('id')}")
    ok &= match

    # ③ 组织仓写权限
    probe = f"/repos/{creds['FORGEJO_ORG']}/admission-baselines/collaborators/{creds['FORGEJO_USER']}/permission"
    status, _, perm = c.json_call(probe)
    if status == 200 and isinstance(perm, dict):
        got = perm.get("permission")
        print(f"[3/3] PERMISSION={got} repo={creds['FORGEJO_ORG']}/admission-baselines")
        ok &= got in ("write", "admin")
    else:
        print(f"[3/3] PERMISSION={status} {perm}（目标仓不存在则跳过，不算失败）")

    print("VERIFY=" + ("PASS" if ok else "FAIL"))
    return 0 if ok else 1


def cmd_whoami(c: Client, _creds: dict) -> int:
    status, _, who = c.json_call("/user")
    print(f"HTTP={status}")
    if isinstance(who, dict):
        print(json.dumps({k: who.get(k) for k in
                          ("id", "login", "full_name", "email", "is_admin", "created")},
                         ensure_ascii=False, indent=2))
    else:
        print(who)
    return 0 if status == 200 else 1


def cmd_scopes(c: Client, creds: dict) -> int:
    status, _, tokens = c.json_call(f"/users/{creds['FORGEJO_USER']}/tokens")
    print(f"HTTP={status}")
    if isinstance(tokens, list):
        for t in tokens:
            print(f"  id={t.get('id')} name={t.get('name')} scopes={t.get('scopes')}")
    else:
        print(tokens)
    return 0


# ---------------------------------------------------------------- 便捷子命令
def _echo(status: int, payload) -> int:
    print(f"HTTP={status}")
    if isinstance(payload, (dict, list)):
        print(json.dumps(payload, ensure_ascii=False, indent=2)[:4000])
    elif payload:
        print(payload)
    return 0 if 200 <= status < 300 else 1


def cmd_get(c: Client, a) -> int:
    s, _, p = c.json_call(a.path)
    return _echo(s, p)


def cmd_repos(c: Client, _a) -> int:
    s, h, p = c.json_call("/user/repos?limit=50&page=1")
    print(f"HTTP={s} X-Total-Count={h.get('X-Total-Count')} 返回={len(p) if isinstance(p,list) else 'n/a'}")
    if isinstance(p, list):
        for r in p:
            print(f"  {r.get('full_name'):40s} private={r.get('private')} default={r.get('default_branch')}")
    return 0


def cmd_branches(c: Client, a) -> int:
    s, _, p = c.json_call(f"/repos/{a.repo}/branches")
    print(f"HTTP={s}")
    if isinstance(p, list):
        for b in p:
            print(f"  {b.get('name')}  {((b.get('commit') or {}).get('id') or '')[:12]}")
    else:
        print(p)
    return 0


def cmd_issues(c: Client, a) -> int:
    s, h, p = c.json_call(f"/repos/{a.repo}/issues?state=all&limit=30")
    print(f"HTTP={s} X-Total-Count={h.get('X-Total-Count')}")
    if isinstance(p, list):
        for i in p:
            print(f"  #{i.get('number')} [{i.get('state')}] {i.get('title')}")
    else:
        print(p)
    return 0


def cmd_pulls(c: Client, a) -> int:
    s, h, p = c.json_call(f"/repos/{a.repo}/pulls?state=all&limit=30")
    print(f"HTTP={s} X-Total-Count={h.get('X-Total-Count')}")
    if isinstance(p, list):
        for i in p:
            print(f"  #{i.get('number')} [{i.get('state')}] {i.get('title')}"
                  f" head={(i.get('head') or {}).get('ref')} -> base={(i.get('base') or {}).get('ref')}")
    else:
        print(p)
    return 0


def cmd_pr_create(c: Client, a) -> int:
    body = {"head": a.head, "base": a.base, "title": a.title}
    if a.body:
        body["body"] = a.body
    s, _, p = c.json_call(f"/repos/{a.repo}/pulls", "POST", body)
    print(f"HTTP={s}")
    if isinstance(p, dict):
        print(f"PR #{p.get('number')} head.sha={(p.get('head') or {}).get('sha')}")
        print(f"URL={p.get('html_url')}")
    else:
        print(p)
    return 0 if s == 201 else 1


def cmd_issue_create(c: Client, a) -> int:
    body = {"title": a.title}
    if a.body:
        body["body"] = a.body
    s, _, p = c.json_call(f"/repos/{a.repo}/issues", "POST", body)
    print(f"HTTP={s}")
    if isinstance(p, dict):
        print(f"ISSUE #{p.get('number')} URL={p.get('html_url')}")
    else:
        print(p)
    return 0 if s == 201 else 1


def cmd_repo_create(c: Client, a) -> int:
    body = {"name": a.name, "private": not a.public, "auto_init": True}
    s, _, p = c.json_call("/user/repos", "POST", body)
    print(f"HTTP={s}")
    if isinstance(p, dict):
        print(f"REPO={p.get('full_name')} private={p.get('private')} URL={p.get('html_url')}")
    else:
        print(p)
    return 0 if s == 201 else 1


def cmd_repo_delete(c: Client, a) -> int:
    s, _, p = c.json_call(f"/repos/{a.owner}/{a.name}", "DELETE")
    print(f"HTTP={s}（期望 204）")
    if s not in (204,):
        print(p)
    if s == 204:
        s2, _, _ = c.json_call(f"/repos/{a.owner}/{a.name}")
        print(f"删后 GET={s2}（期望 404）")
    return 0 if s == 204 else 1


# ---------------------------------------------------------------- CLI
def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(description="mtest Forgejo API 客户端")
    ap.add_argument("--env-file", default=None, help=f"env 文件路径，默认 {DEFAULT_ENV_FILE}")
    sub = ap.add_subparsers(dest="cmd", required=True)

    sub.add_parser("verify")
    sub.add_parser("whoami")
    sub.add_parser("scopes")
    sub.add_parser("repos")

    p = sub.add_parser("get"); p.add_argument("path")

    for name in ("branches", "issues", "pulls"):
        p = sub.add_parser(name); p.add_argument("repo", help="owner/repo")

    p = sub.add_parser("pr-create")
    p.add_argument("repo")
    p.add_argument("--head", required=True)
    p.add_argument("--base", default="main")
    p.add_argument("--title", required=True)
    p.add_argument("--body", default=None)

    p = sub.add_parser("issue-create")
    p.add_argument("repo")
    p.add_argument("--title", required=True)
    p.add_argument("--body", default=None)

    p = sub.add_parser("repo-create"); p.add_argument("name"); p.add_argument("--public", action="store_true")
    p = sub.add_parser("repo-delete")
    p.add_argument("name")
    p.add_argument("--owner", default=None, help="默认取 FORGEJO_USER")

    a = ap.parse_args(argv)
    creds = load_creds(a.env_file)
    c = Client(creds)

    if a.cmd == "verify":
        return cmd_verify(c, creds)
    if a.cmd == "whoami":
        return cmd_whoami(c, creds)
    if a.cmd == "scopes":
        return cmd_scopes(c, creds)
    if a.cmd == "repos":
        return cmd_repos(c, a)
    if a.cmd == "get":
        return cmd_get(c, a)
    if a.cmd == "branches":
        return cmd_branches(c, a)
    if a.cmd == "issues":
        return cmd_issues(c, a)
    if a.cmd == "pulls":
        return cmd_pulls(c, a)
    if a.cmd == "pr-create":
        return cmd_pr_create(c, a)
    if a.cmd == "issue-create":
        return cmd_issue_create(c, a)
    if a.cmd == "repo-create":
        return cmd_repo_create(c, a)
    if a.cmd == "repo-delete":
        a.owner = a.owner or creds["FORGEJO_USER"]
        return cmd_repo_delete(c, a)
    ap.error("unknown command")


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
