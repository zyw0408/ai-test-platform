#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""测试分支流水线 · 独立服务页

起服务：
    python tools/pipeline_map/serve.py --port 8770 --token <口令>

页面负责"选站点 / 选模型 / 点分支 / 点执行"，服务端把选择翻成 Jenkins 参数并发起构建。
凭据只从 .secrets/jenkins.env 读，不出现在网页、不写日志、不进命令行。
默认监听 0.0.0.0，局域网可用；接口为相对路径，可直接挂在反代子目录（如 /ai-test/）下。
"""
from __future__ import annotations

import argparse
import base64
import json
import os
import re
import socket
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
ENV_FILE = ROOT / ".secrets" / "jenkins.env"
JOB = "ai-test-platform-launch"   # 入口 Job：收参数、转派下游
RUN_JOB = "ai-test-platform"      # 真正的流水线 Job：产出 results/** 工件
GROUPS = ["G01", "G02", "G03", "G04", "G05", "G06", "G07", "G08", "G09", "G10", "G11", "G12"]


def load_creds(env_file: Path | None = None) -> tuple[str, str, str]:
    """优先取环境变量，其次读 env 文件；两者都不全就退出。

    env 文件格式随意，只要能匹配到 JENKINS_URL / JENKINS_USER / JENKINS_API_TOKEN 三行。
    """
    url = os.environ.get("JENKINS_URL", "").strip()
    user = os.environ.get("JENKINS_USER", "").strip()
    token = os.environ.get("JENKINS_API_TOKEN", "").strip()
    if url and user and token:
        return url.rstrip("/"), user, token

    path = env_file or ENV_FILE
    if not path.exists():
        raise SystemExit(
            f"缺少凭据：既没有环境变量 JENKINS_URL/JENKINS_USER/JENKINS_API_TOKEN，"
            f"也找不到 env 文件 {path}（可用 --env-file 指定）"
        )
    text = path.read_text(encoding="utf-8", errors="ignore")

    def grab(key: str) -> str:
        m = re.search(rf"{key}\s*=\s*\"?([^\"\r\n]+)", text)
        return m.group(1).strip() if m else ""

    url, user, token = grab("JENKINS_URL"), grab("JENKINS_USER"), grab("JENKINS_API_TOKEN")
    if not (url and user and token):
        raise SystemExit(f"{path} 缺少 JENKINS_URL / JENKINS_USER / JENKINS_API_TOKEN")
    return url.rstrip("/"), user, token


class Jenkins:
    def __init__(self, env_file: Path | None = None) -> None:
        self.base, user, token = load_creds(env_file)
        raw = base64.b64encode(f"{user}:{token}".encode()).decode()
        self.auth = f"Basic {raw}"

    def call(self, path: str, data: bytes | None = None, ctype: str | None = None, method: str | None = None) -> tuple[int, bytes]:
        req = urllib.request.Request(self.base + path, data=data, method=method or ("POST" if data else "GET"))
        req.add_header("Authorization", self.auth)
        if ctype:
            req.add_header("Content-Type", ctype)
        try:
            with urllib.request.urlopen(req, timeout=60) as r:
                return r.status, r.read()
        except urllib.error.HTTPError as e:
            return e.code, e.read()
        except Exception as e:  # noqa: BLE001
            return 599, str(e).encode()

    def crumb(self) -> dict[str, str]:
        code, body = self.call("/crumbIssuer/api/json")
        if code != 200:
            return {}
        try:
            d = json.loads(body)
            return {d["crumbRequestField"]: d["crumb"]}
        except Exception:  # noqa: BLE001
            return {}

    def trigger(self, params: list[tuple[str, str]]) -> tuple[int, str]:
        body = urllib.parse.urlencode(params).encode()
        headers = self.crumb()
        req = urllib.request.Request(f"{self.base}/job/{JOB}/buildWithParameters", data=body, method="POST")
        req.add_header("Authorization", self.auth)
        req.add_header("Content-Type", "application/x-www-form-urlencoded")
        for k, v in headers.items():
            req.add_header(k, v)
        try:
            with urllib.request.urlopen(req, timeout=60) as r:
                return r.status, r.headers.get("Location", "")
        except urllib.error.HTTPError as e:
            return e.code, e.read()[:400].decode("utf-8", "ignore")
        except Exception as e:  # noqa: BLE001
            return 599, str(e)

    def last_run(self) -> dict:
        """下游 Job 最近一次构建 + 每个节点的结果，供页面卡片显示。

        结果优先解析 results/summary.md（门禁阶段写的 Markdown 表），
        构建还没跑完时退回 artifacts 列表，此时节点状态未知（"—"）。
        """
        code, body = self.call(
            f"/job/{RUN_JOB}/lastBuild/api/json?tree=number,result,building,timestamp,duration,url"
        )
        if code != 200:
            return {"number": 0, "result": "", "building": False, "rows": [], "error": code}
        try:
            info = json.loads(body)
        except Exception:  # noqa: BLE001
            return {"number": 0, "result": "", "building": False, "rows": [], "error": "bad json"}

        number = info.get("number") or 0
        rows: list[dict[str, str]] = []
        if number:
            code2, body2 = self.call(f"/job/{RUN_JOB}/{number}/artifact/results/summary.md")
            if code2 == 200:
                for line in body2.decode("utf-8", "ignore").splitlines():
                    cells = [c.strip() for c in line.strip().strip("|").split("|")]
                    if len(cells) >= 3 and re.fullmatch(r"G\d{2}", cells[0]):
                        rows.append({"gid": cells[0], "node": cells[1].strip("`"), "status": cells[2].upper()})
            if not rows:  # 构建进行中或老构建没有 summary.md
                code3, body3 = self.call(f"/job/{RUN_JOB}/{number}/api/json?tree=artifacts[relativePath]")
                if code3 == 200:
                    try:
                        arts = json.loads(body3).get("artifacts", [])
                    except Exception:  # noqa: BLE001
                        arts = []
                    for a in arts:
                        m = re.match(r"results/status/(G\d{2})__(.+)\.txt$", a.get("relativePath", ""))
                        if m:
                            rows.append({"gid": m.group(1), "node": m.group(2), "status": "—"})
        return {
            "number": number,
            "result": info.get("result") or ("BUILDING" if info.get("building") else ""),
            "building": bool(info.get("building")),
            "timestamp": info.get("timestamp"),
            "duration": info.get("duration"),
            "url": info.get("url", ""),
            "rows": rows,
        }


class Handler(BaseHTTPRequestHandler):
    jenkins: Jenkins | None = None

    def log_message(self, fmt, *args):  # 静音默认访问日志
        pass

    def _send(self, code: int, payload: bytes, ctype: str = "application/json; charset=utf-8") -> None:
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def do_GET(self):  # noqa: N802
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        q = urllib.parse.parse_qs(parsed.query)

        # 访问口令：带 ?t=<token> 打开一次，之后靠 cookie 通行
        if self.token and not self._authed():
            if q.get("t", [""])[0] == self.token:
                self.send_response(302)
                self.send_header("Set-Cookie", f"map_token={self.token}; Path=/; HttpOnly; SameSite=Lax")
                # 相对跳转：挂在反代子目录（如 /ai-test/）时也能回到本页
                self.send_header("Location", "./")
                self.end_headers()
                return
            return self._send(401, "需要访问口令：在本页地址后加 ?t=<口令> 打开一次即可".encode(), "text/plain; charset=utf-8")

        if path in ("/", "/index.html"):
            html = (Path(__file__).parent / "index.html").read_bytes()
            return self._send(200, html, "text/html; charset=utf-8")
        if path == "/api/health":
            return self._send(200, json.dumps({"ok": True, "job": JOB}).encode())
        if path == "/api/status":
            job = q.get("job", [JOB])[0]
            build = q.get("build", [""])[0]
            if build:
                target = f"/job/{job}/{build}/api/json?tree=number,result,building,duration,displayName"
            else:
                target = f"/job/{job}/api/json?tree=lastBuild[number,result,building,duration]"
            code, body = self.jenkins.call(target)
            return self._send(code if code == 200 else 502, body)
        if path == "/api/last":
            return self._send(200, json.dumps(self.jenkins.last_run()).encode())
        return self._send(404, b'{"error":"not found"}')

    def _authed(self) -> bool:
        if self.headers.get("X-Map-Token") == self.token:
            return True
        cookie = self.headers.get("Cookie", "")
        for part in cookie.split(";"):
            k, _, v = part.strip().partition("=")
            if k == "map_token" and v == self.token:
                return True
        return False

    def do_POST(self):  # noqa: N802
        path = urllib.parse.urlparse(self.path).path
        if self.token and not self._authed():
            return self._send(401, b'{"error":"unauthorized"}')
        if path != "/api/build":
            return self._send(404, b'{"error":"not found"}')
        try:
            n = int(self.headers.get("Content-Length", "0"))
            payload = json.loads(self.rfile.read(n) or b"{}")
        except Exception:  # noqa: BLE001
            return self._send(400, b'{"error":"bad json"}')

        groups = [g for g in payload.get("groups", []) if g in GROUPS]
        # 入口 Job 的分组参数是 Active Choices 多选（GROUPS），取值为逗号拼接的 id，
        # 由入口 Job 再拆成 G01..G11 的布尔值转派给下游流水线。
        params: list[tuple[str, str]] = [
            ("SITE", str(payload.get("site", "cn"))),
            ("CHANNELS", str(payload.get("channel", ""))),
            ("MODELS", str(payload.get("model", ""))),
            ("GROUPS", ",".join(groups) if groups else "G01"),
            ("PIN_SPLIT_CASES", "true" if payload.get("pinSplit", True) else "false"),
            ("DRY_RUN", "true" if payload.get("dryRun", True) else "false"),
        ]

        code, extra = self.jenkins.trigger(params)
        result = {"status": code, "location": extra, "params": dict(params)}
        return self._send(200 if code in (200, 201, 302) else 502, json.dumps(result).encode())


def lan_ips() -> list[str]:
    ips = []
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            ip = info[4][0]
            if not ip.startswith("127.") and ip not in ips:
                ips.append(ip)
    except Exception:  # noqa: BLE001
        pass
    return ips


def main() -> None:
    ap = argparse.ArgumentParser(description="测试分支流水线 · 独立服务页")
    ap.add_argument("--port", type=int, default=8770)
    ap.add_argument("--host", default="0.0.0.0")
    ap.add_argument("--token", default=os.environ.get("MAP_TOKEN", ""), help="访问口令；留空表示不校验")
    ap.add_argument("--env-file", default="", help="凭据文件路径；留空则用仓库内 .secrets/jenkins.env")
    args = ap.parse_args()

    Handler.jenkins = Jenkins(Path(args.env_file) if args.env_file else None)
    Handler.token = args.token
    srv = ThreadingHTTPServer((args.host, args.port), Handler)
    print(f"服务已启动：http://127.0.0.1:{args.port}/  （目标 Job：{JOB}）")
    for ip in lan_ips():
        suffix = f"?t={args.token}" if args.token else ""
        print(f"  局域网访问：http://{ip}:{args.port}/{suffix}")
    if not args.token:
        print("  ⚠ 未设访问口令（--token 或环境变量 MAP_TOKEN），同网段任何人都能触发构建")
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print("\n已停止")


if __name__ == "__main__":
    main()

