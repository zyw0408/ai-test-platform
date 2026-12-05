#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""测试分支流水线 · 本地图谱应用

一条命令起一个本地网页：
    python tools/pipeline_map/serve.py --port 8770

网页负责"选站点 / 选模型 / 点分支"，服务端负责把选择翻译成 Jenkins 参数并发起构建。
凭据只从 .secrets/jenkins.env 读，不出现在网页、不写进日志。
"""
from __future__ import annotations

import argparse
import base64
import json
import re
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
ENV_FILE = ROOT / ".secrets" / "jenkins.env"
JOB = "ai-test-platform-launch"
GROUPS = ["G01", "G02", "G03", "G04", "G05", "G06", "G07", "G08", "G09", "G10", "G11"]


def load_creds() -> tuple[str, str, str]:
    if not ENV_FILE.exists():
        raise SystemExit(f"缺少凭据文件：{ENV_FILE}")
    text = ENV_FILE.read_text(encoding="utf-8", errors="ignore")

    def grab(key: str) -> str:
        m = re.search(rf"{key}\s*=\s*\"?([^\"\r\n]+)", text)
        return m.group(1).strip() if m else ""

    url, user, token = grab("JENKINS_URL"), grab("JENKINS_USER"), grab("JENKINS_API_TOKEN")
    if not (url and user and token):
        raise SystemExit("jenkins.env 缺少 JENKINS_URL / JENKINS_USER / JENKINS_API_TOKEN")
    return url.rstrip("/"), user, token


class Jenkins:
    def __init__(self) -> None:
        self.base, user, token = load_creds()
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
        path = urllib.parse.urlparse(self.path).path
        if path in ("/", "/index.html"):
            html = (Path(__file__).parent / "index.html").read_bytes()
            return self._send(200, html, "text/html; charset=utf-8")
        if path == "/api/health":
            return self._send(200, json.dumps({"ok": True, "job": JOB}).encode())
        if path == "/api/status":
            q = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            job = q.get("job", [JOB])[0]
            build = q.get("build", [""])[0]
            if build:
                target = f"/job/{job}/{build}/api/json?tree=number,result,building,duration,displayName"
            else:
                target = f"/job/{job}/api/json?tree=lastBuild[number,result,building,duration]"
            code, body = self.jenkins.call(target)
            return self._send(code if code == 200 else 502, body)
        return self._send(404, b'{"error":"not found"}')

    def do_POST(self):  # noqa: N802
        path = urllib.parse.urlparse(self.path).path
        if path != "/api/build":
            return self._send(404, b'{"error":"not found"}')
        try:
            n = int(self.headers.get("Content-Length", "0"))
            payload = json.loads(self.rfile.read(n) or b"{}")
        except Exception:  # noqa: BLE001
            return self._send(400, b'{"error":"bad json"}')

        groups = [g for g in payload.get("groups", []) if g in GROUPS]
        params: list[tuple[str, str]] = [
            ("SITE", str(payload.get("site", "cn"))),
            ("CHANNELS", str(payload.get("channel", ""))),
            ("MODELS", str(payload.get("model", ""))),
            ("PIN_SPLIT_CASES", "true" if payload.get("pinSplit", True) else "false"),
            ("DRY_RUN", "true" if payload.get("dryRun", True) else "false"),
        ]
        for g in GROUPS:
            params.append((g, "true" if g in groups else "false"))

        code, extra = self.jenkins.trigger(params)
        result = {"status": code, "location": extra, "params": dict(params)}
        return self._send(200 if code in (200, 201, 302) else 502, json.dumps(result).encode())


def main() -> None:
    ap = argparse.ArgumentParser(description="测试分支流水线本地图谱应用")
    ap.add_argument("--port", type=int, default=8770)
    ap.add_argument("--host", default="127.0.0.1")
    args = ap.parse_args()

    Handler.jenkins = Jenkins()
    srv = ThreadingHTTPServer((args.host, args.port), Handler)
    print(f"图谱应用已启动：http://{args.host}:{args.port}/  （目标 Job：{JOB}）")
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print("\n已停止")


if __name__ == "__main__":
    main()
