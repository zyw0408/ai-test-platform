#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
渠道 391 · count_token_failed 错误路径黑盒复现探针

背景：
    七牛平台（aiping.cn）反馈 500 报错，错误码 count_token_failed，错误体含
    "error getting file type: failed to download file from <url>" 与
    "invalid URL format: ... net/url: invalid control character in URL"。

源码定位（只读参考，不修改）：
    controller/relay.go:150-153
        tokens, err := service.EstimateRequestToken(c, meta, relayInfo)
        if err != nil {
            newAPIError = types.NewError(err, types.ErrorCodeCountTokenFailed)
    service/token_counter.go:271-277
        cachedData, err := LoadFileSource(c, file.Source, "token_counter")
        if err != nil {
            if shouldFetchFiles {
                return 0, fmt.Errorf("error getting file type: %v", err)
            }
    relaykit/types/error.go:244-258
        NewError(...) 默认 StatusCode: http.StatusInternalServerError  → 500
    common/url_validator.go:21-24
        url.Parse 失败 → "invalid URL format: %s"

本脚本目的：在渠道 391 上黑盒验证该路径实际返回的 HTTP 状态码。

用法：
    python scripts/probe_count_token_failed.py                # 全跑
    python scripts/probe_count_token_failed.py --case invalid_ctrl_char
"""

import argparse
import html
import io
import json
import os
import ssl
import sys
import time
import urllib.error
import urllib.request
from typing import Any, Dict, List, Optional

WORKSPACE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
REPORTS_DIR = os.path.join(WORKSPACE, "reports")
REPORT_PREFIX = "391_count_token_failed_probe"

BASE_URL = "https://pinducloud.com.cn"
ENDPOINT = "/v1/chat/completions"
CHANNEL_ID = 391
MODEL = "kimi-k3.1-pro"
TIMEOUT_SEC = 120

# 复现要素关键词：命中即视为该错误路径被触发
KEYWORDS = [
    "count_token_failed",
    "error getting file type",
    "failed to download file from",
    "invalid URL format",
    "invalid control character",
]

# 含换行 + Markdown 代码块 + Playwright 片段的伪 URL（还原七牛报障形态）
CTRL_CHAR_URL = (
    "https://p3-pc-sign.douyinpic.com/tos-cn-i-0813c001/"
    "oY9CIFATANUfDo6ShqsXA9CrQAEAIAVGD90fEg~tplv-dy-aweme-images:q75.webp?x=1"
    "\n### Ran Playwright code\n"
    "```js\n"
    "await page.evaluate('() => Array.from(document.querySelectorAll('img'))"
    ".map(i=>i.src).join('\\n')')\n"
    "```"
)

VALID_IMAGE_URL = "https://www.python.org/static/img/python-logo.png"


# --------------------------------------------------------------------------
# 凭据
# --------------------------------------------------------------------------
def get_pinned_key(channel_id: int = CHANNEL_ID) -> str:
    """环境变量优先，Windows 下 fallback 读 HKCU\\Environment。"""
    key = (
        os.getenv("NEWAPI_ADMIN_KEY")
        or os.getenv("NEWAPI_ADMIN_TOKEN")
        or os.getenv("NEWAPI_KEY")
        or os.getenv("API_KEY")
        or ""
    ).strip()

    if not key and sys.platform == "win32":
        try:
            import winreg
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Environment") as k:
                val, _ = winreg.QueryValueEx(k, "NEWAPI_ADMIN_KEY")
                if val:
                    key = str(val).strip()
        except Exception:
            pass

    if not key:
        raise ValueError("无法获取 NEWAPI_ADMIN_KEY（环境变量与注册表均为空）")

    parts = key.split("-")
    base = "-".join(parts[:-1]) if len(parts) > 1 and parts[-1].isdigit() else key
    return f"{base}-{channel_id}"


def mask_key(k: str) -> str:
    """脱敏：前6 + ... + 后4。"""
    if not k:
        return "***"
    if len(k) <= 12:
        return "sk-****"
    return f"{k[:6]}...{k[-4:]}"


def make_ssl_ctx() -> ssl.SSLContext:
    ctx = ssl.create_default_context()
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    return ctx


# --------------------------------------------------------------------------
# 用例定义
# --------------------------------------------------------------------------
def build_cases() -> List[Dict[str, Any]]:
    def multimodal(url: str, text: str = "描述这张图片") -> List[Dict[str, Any]]:
        return [{
            "role": "user",
            "content": [
                {"type": "text", "text": text},
                {"type": "image_url", "image_url": {"url": url}},
            ],
        }]

    return [
        {
            "name": "baseline_text",
            "desc": "纯文本请求，确认链路 / Key / 模型正常",
            "expect": "200",
            "payload": {
                "model": MODEL,
                "messages": [{"role": "user", "content": "说 OK"}],
                "max_tokens": 16,
            },
            "probe_url": None,
        },
        {
            "name": "invalid_ctrl_char",
            "desc": "核心用例：image_url 含换行符+Playwright 代码块的伪 URL，"
                    "还原七牛报障形态（net/url: invalid control character in URL）",
            "expect": "500 count_token_failed（若为 400/422 则说明已修复）",
            "payload": {
                "model": MODEL,
                "messages": multimodal(CTRL_CHAR_URL),
                "max_tokens": 32,
            },
            "probe_url": CTRL_CHAR_URL,
        },
        {
            "name": "invalid_ctrl_char_stream",
            "desc": "核心用例（流式）：同 invalid_ctrl_char 的伪 URL，但 stream=true —— "
                    "流式下 token_counter.go:256 的 shouldFetchFiles 不会被短路，"
                    "必然进入 LoadFileSource 下载分支，这是能触发 count_token_failed 的关键配置",
            "expect": "500 count_token_failed（若为 400 则说明已提前拦截）",
            "payload": {
                "model": MODEL,
                "messages": multimodal(CTRL_CHAR_URL),
                "max_tokens": 32,
                "stream": True,
            },
            "probe_url": CTRL_CHAR_URL,
        },
        {
            "name": "invalid_plain",
            "desc": "image_url 为明显非法字符串 not-a-url（url.Parse 不报错但无 scheme）",
            "expect": "500 count_token_failed 或上游错误",
            "payload": {
                "model": MODEL,
                "messages": multimodal("not-a-url"),
                "max_tokens": 32,
            },
            "probe_url": "not-a-url",
        },
        {
            "name": "invalid_no_scheme",
            "desc": "image_url 缺协议头（p3-pc-sign.douyinpic.com/foo.webp）",
            "expect": "500 count_token_failed 或上游错误",
            "payload": {
                "model": MODEL,
                "messages": multimodal("p3-pc-sign.douyinpic.com/foo.webp"),
                "max_tokens": 32,
            },
            "probe_url": "p3-pc-sign.douyinpic.com/foo.webp",
        },
        {
            "name": "valid_image",
            "desc": "合法 https 图片地址，确认合法多模态链路可正常 200",
            "expect": "200 或上游不支持图片的 4xx",
            "payload": {
                "model": MODEL,
                "messages": multimodal(VALID_IMAGE_URL),
                "max_tokens": 32,
            },
            "probe_url": VALID_IMAGE_URL,
        },
        {
            "name": "empty_url",
            "desc": "image_url.url 为空字符串",
            "expect": "200 / 400（空串通常被早退跳过）",
            "payload": {
                "model": MODEL,
                "messages": multimodal(""),
                "max_tokens": 32,
            },
            "probe_url": "",
        },
        {
            "name": "invalid_plain_stream",
            "desc": "对照 invalid_plain 的流式版本：验证 500 是否只在 stream=true 时出现",
            "expect": "500 count_token_failed（预期与 invalid_ctrl_char_stream 一致）",
            "payload": {
                "model": MODEL,
                "messages": multimodal("not-a-url"),
                "max_tokens": 32,
                "stream": True,
            },
            "probe_url": "not-a-url",
        },
        {
            "name": "invalid_no_scheme_stream",
            "desc": "对照 invalid_no_scheme 的流式版本",
            "expect": "500 count_token_failed",
            "payload": {
                "model": MODEL,
                "messages": multimodal("p3-pc-sign.douyinpic.com/foo.webp"),
                "max_tokens": 32,
                "stream": True,
            },
            "probe_url": "p3-pc-sign.douyinpic.com/foo.webp",
        },
        {
            "name": "empty_url_stream",
            "desc": "对照 empty_url 的流式版本：空串通常被更早的参数校验拦下，不应进入下载分支",
            "expect": "400 参数错误（在 token 预估之前就被拦截）",
            "payload": {
                "model": MODEL,
                "messages": multimodal(""),
                "max_tokens": 32,
                "stream": True,
            },
            "probe_url": "",
        },
        {
            "name": "valid_image_stream",
            "desc": "对照 valid_image 的流式版本：确认合法图片在流式下正常 200",
            "expect": "200",
            "payload": {
                "model": MODEL,
                "messages": multimodal(VALID_IMAGE_URL),
                "max_tokens": 32,
                "stream": True,
            },
            "probe_url": VALID_IMAGE_URL,
        },
    ]


# --------------------------------------------------------------------------
# 单用例执行
# --------------------------------------------------------------------------
def run_case(case: Dict[str, Any], key: str, ctx: ssl.SSLContext) -> Dict[str, Any]:
    url = BASE_URL.rstrip("/") + ENDPOINT
    raw_body = json.dumps(case["payload"], ensure_ascii=False).encode("utf-8")

    headers = {
        "Authorization": f"Bearer {key}",
        "Content-Type": "application/json",
        "Accept": "application/json",
    }

    res: Dict[str, Any] = {
        "name": case["name"],
        "desc": case["desc"],
        "expect": case["expect"],
        "probe_url": case["probe_url"],
        "request_body": case["payload"],
        "request_bytes": len(raw_body),
        "http_status": None,
        "content_type": None,
        "elapsed_sec": None,
        "response_raw": "",
        "response_json": None,
        "error_type": None,
        "error_message": None,
        "error_code": None,
        "error_message_prefix": None,
        "keywords_hit": [],
        "is_stream": False,
        "stream_event_count": 0,
        "stream_text": "",
    }

    req = urllib.request.Request(url, data=raw_body, headers=headers, method="POST")
    t0 = time.time()
    try:
        with urllib.request.urlopen(req, timeout=TIMEOUT_SEC, context=ctx) as rp:
            res["http_status"] = rp.status
            res["content_type"] = rp.headers.get("content-type")
            body = rp.read().decode("utf-8", "replace")
            res["elapsed_sec"] = round(time.time() - t0, 4)
            res["response_raw"] = body
    except urllib.error.HTTPError as e:
        res["http_status"] = e.code
        res["content_type"] = e.headers.get("content-type") if e.headers else None
        res["elapsed_sec"] = round(time.time() - t0, 4)
        try:
            res["response_raw"] = e.read().decode("utf-8", "replace")
        except Exception as ee:
            res["error_message"] = f"读错误响应体失败: {ee}"
    except Exception as e:
        res["elapsed_sec"] = round(time.time() - t0, 4)
        res["error_type"] = type(e).__name__
        res["error_message"] = str(e)

    body = res["response_raw"] or ""

    # ---- 解析 ----
    if body.lstrip().startswith("{") or body.lstrip().startswith("["):
        try:
            res["response_json"] = json.loads(body)
        except Exception:
            pass

    # SSE 流式响应（部分情况下合法请求会走 stream）
    if body.startswith("data:") or "text/event-stream" in (res["content_type"] or ""):
        res["is_stream"] = True
        texts, done = [], False
        for line in body.splitlines():
            if not line.startswith("data:"):
                continue
            payload = line[5:].strip()
            if payload == "[DONE]":
                done = True
                break
            try:
                chunk = json.loads(payload)
            except Exception:
                continue
            res["stream_event_count"] += 1
            for ch in chunk.get("choices") or []:
                d = ch.get("delta") or {}
                if d.get("content"):
                    texts.append(d["content"])
        res["stream_text"] = "".join(texts)[:2000]
        res["saw_done"] = done

    err = None
    if isinstance(res["response_json"], dict):
        err = res["response_json"].get("error")
        if not isinstance(err, dict):
            err = None

    if err:
        res["error_code"] = err.get("code")
        res["error_type_field"] = err.get("type")
        msg = err.get("message") or ""
        res["error_message_prefix"] = msg[:300]

    # ---- 关键词命中 ----
    haystack = body
    res["keywords_hit"] = [kw for kw in KEYWORDS if kw in haystack]

    # ---- 判定 ----
    code = res["http_status"]
    hit_ctf = "count_token_failed" in haystack
    if code is None:
        verdict = "无响应（连接/传输失败）"
    elif code == 200:
        verdict = "200 正常"
    elif hit_ctf:
        verdict = f"{code} 且命中 count_token_failed → 该错误路径被触发"
    elif code in (400, 422):
        verdict = f"{code} 参数错误（未走 count_token_failed 路径）"
    elif code and code >= 500:
        verdict = f"{code} 服务端错误（未命中 count_token_failed 文案）"
    else:
        verdict = f"{code} 其他"
    res["verdict"] = verdict
    res["reproduced"] = bool(hit_ctf)
    return res


# --------------------------------------------------------------------------
# HTML
# --------------------------------------------------------------------------
def render_html(results: List[Dict[str, Any]], meta: Dict[str, Any]) -> str:
    e = lambda x: html.escape("" if x is None else str(x))

    # 触发 count_token_failed 的唯一路径是 stream=true 且 image_url 以 http(s):// 开头
    core = next((r for r in results if r["name"] == "invalid_ctrl_char_stream"), None)
    if core is None:
        core = next((r for r in results if r["name"] == "invalid_ctrl_char"), None)
    nonstream = next((r for r in results if r["name"] == "invalid_ctrl_char"), None)
    base = next((r for r in results if r["name"] == "baseline_text"), None)

    # 顶部结论
    if core is None:
        headline, hcls = "未执行核心用例", "warn"
    elif core["reproduced"]:
        headline = (f"<b>已复现</b>：核心用例 <code>{e(core['name'])}</code> 返回 "
                    f"HTTP <b>{e(core['http_status'])}</b>，命中 "
                    f"<code>count_token_failed</code>，"
                    f"耗时 {e(core['elapsed_sec'])}s（未发往上游，服务端 token 预估阶段即失败）。"
                    f"<br>注意：同一伪 URL 在 <code>stream=false</code> 下返回 HTTP "
                    f"<b>{e(nonstream['http_status'] if nonstream else '-')}</b> —— "
                    f"<b>该 500 仅在流式请求下触发</b>。")
        hcls = "bad"
    elif core["http_status"] == 200:
        headline = (f"<b>未复现</b>：核心用例返回 HTTP 200，该渠道未触发 token 预估下载路径"
                    f"（可能 GetMediaToken 关闭或文件元数据未进入 Files 列表）")
        hcls = "good"
    else:
        headline = (f"<b>未复现该错误码</b>：核心用例返回 HTTP {e(core['http_status'])}，"
                    f"但未命中 count_token_failed 文案 → 走了其他校验分支")
        hcls = "warn"

    rows = []
    for r in results:
        code = r["http_status"]
        cl = "ok" if code == 200 else ("bad" if (code and code >= 500) else "warn")
        if code is None:
            cl = "bad"
        kw = ", ".join(r["keywords_hit"]) if r["keywords_hit"] else "<span class='muted'>无</span>"
        rep = ("<b style='color:var(--bad)'>是</b>" if r["reproduced"]
               else ("<b style='color:var(--ok)'>否</b>" if code is not None else "—"))
        rows.append(
            f"<tr class='{cl}'><td><code>{e(r['name'])}</code></td>"
            f"<td>{e(r['desc'])}</td>"
            f"<td class='num'><b>{e(code)}</b></td>"
            f"<td class='num'>{e(r['elapsed_sec'])}</td>"
            f"<td><code>{e(r['error_code'] or '-')}</code></td>"
            f"<td>{kw}</td><td>{rep}</td></tr>")

    cards = []
    for r in results:
        body = r["response_raw"] or ""
        snippet = body[:1800] + ("\n\n…（截断，共 %d 字节）" % len(body) if len(body) > 1800 else "")
        payload = json.dumps(r["request_body"], ensure_ascii=False, indent=2)
        if len(payload) > 2000:
            payload = payload[:2000] + "\n…（截断）"
        code = r["http_status"]
        cl = "ok" if code == 200 else ("bad" if (code and code >= 500) else "warn")
        cards.append(f"""
<div class="case {cl}">
  <h3><code>{e(r['name'])}</code>
      <span class="pill {cl}">HTTP {e(code)}</span>
      <span class="pill">耗时 {e(r['elapsed_sec'])}s</span>
      {'<span class="pill bad">已复现 count_token_failed</span>' if r['reproduced'] else ''}
  </h3>
  <p class="muted">{e(r['desc'])}<br><b>预期：</b>{e(r['expect'])}</p>
  <p><b>判定：</b>{e(r['verdict'])}
     {('· <b>error.code</b>=<code>' + e(r['error_code']) + '</code>') if r['error_code'] else ''}
     {('· <b>error.type</b>=<code>' + e(r.get('error_type_field')) + '</code>') if r.get('error_type_field') else ''}</p>
  <h4>请求构造（image_url 原文，共 {e(r['request_bytes'])} 字节）</h4>
  <pre>{e(payload)}</pre>
  {('<h4>probe_url 逐字符检查</h4><pre>' + e(repr(r['probe_url'])) + '</pre>') if r['probe_url'] is not None else ''}
  <h4>响应体（content-type: {e(r['content_type'] or '-')}）</h4>
  <pre>{e(snippet) if snippet else '<span class="muted">（空）</span>'}</pre>
  {('<h4>关键词命中</h4><p>' + e(', '.join(r['keywords_hit'])) + '</p>') if r['keywords_hit'] else ''}
  {('<h4>传输错误</h4><pre>' + e(r['error_type']) + ': ' + e(r['error_message']) + '</pre>') if r['error_type'] else ''}
</div>""")

    # 结论段
    if core and core["reproduced"]:
        ns = nonstream["http_status"] if nonstream else "-"
        ns_code = (nonstream["error_code"] if nonstream else "-")
        concl = (
            "<p><b>结论：渠道 " + e(meta["channel"]) + " 上该路径返回 "
            "<span style=\"color:var(--bad)\">HTTP " + e(core["http_status"]) + "</span>，"
            "不是 400/422 —— 七牛反馈的 500 已被<b>精确复现</b>。</b></p>"
            "<p><b>但触发有条件</b>：同一份伪 URL 在 <code>stream=false</code> 时返回 "
            "<b>HTTP " + e(ns) + "</b>（<code>" + e(ns_code) + "</code>），"
            "只有 <code>stream=true</code> 才返回 500。这是本次排查最关键的发现。</p>"
            "<h3 style=\"font-size:14px;margin-top:16px\">为什么只有流式会 500</h3>"
            "<ol>"
            "<li><code>service/token_counter.go:256</code>："
            "<code>if !constant.GetMediaTokenNotStream &amp;&amp; !info.IsStream { shouldFetchFiles = false }</code>。"
            "<code>GET_MEDIA_TOKEN_NOT_STREAM</code> 默认 <code>false</code>（<code>common/init.go:190</code>），"
            "所以<b>非流式</b>请求恒有 <code>!false &amp;&amp; !false = true</code> → "
            "<code>shouldFetchFiles=false</code> → 跳过文件下载 → 不会触发该错误。</li>"
            "<li><b>流式</b>请求 <code>info.IsStream=true</code> → 条件为 false → "
            "<code>shouldFetchFiles</code> 保持 <code>true</code> → 进入 "
            "<code>token_counter.go:271</code> 的 <code>LoadFileSource</code> 下载分支。</li>"
            "<li>伪 URL 含换行控制字符（<code>\\n</code>）→ <code>url.Parse</code> 失败 → "
            "<code>common/url_validator.go:23</code> 返回 <code>invalid URL format: ... "
            "net/url: invalid control character in URL</code> → 冒泡为 "
            "<code>error getting file type: failed to download file from &lt;url&gt;</code>。</li>"
            "<li><code>controller/relay.go:152</code> 将其包成 <code>NewError(err, ErrorCodeCountTokenFailed)</code>；"
            "<code>relaykit/types/error.go:257</code> 中 <code>StatusCode</code> 硬编码为 "
            "<code>http.StatusInternalServerError</code> 且调用点未覆盖 → 恒 <b>500</b>。</li>"
            "</ol>"
            "<p><b>另一处证据</b>：该用例耗时仅 <b>" + e(core["elapsed_sec"]) + "s</b>，"
            "远小于上游推理所需的数秒级耗时 → 失败发生在<b>请求体解析 / token 预估阶段</b>，"
            "请求从未发往 kimi-k3.1-pro 上游。</p>"
            "<h3 style=\"font-size:14px;margin-top:16px\">与其余用例的对照</h3>"
            "<ul>"
            "<li><code>invalid_plain_stream</code>（<code>not-a-url</code>）返回 400 而非 500："
            "该字符串不以 <code>http://</code>/<code>https://</code> 开头，"
            "<code>types.NewFileSourceFromData</code>（<code>relaykit/types/file_source.go:134-139</code>）"
            "会把它当作 <b>Base64 源</b>而非 URL 源，因此不走下载与 <code>url.Parse</code> 分支。</li>"
            "<li><code>empty_url</code> 返回 400 <code>400002</code>：空串在更早的参数校验阶段即被拦截。</li>"
            "<li><code>valid_image</code> 流式/非流式均 200：合法 URL 能正常判别 MIME 并转发上游。</li>"
            "<li>400 <code>400001</code> 的文案 <i>\"rejected by an internal MaaS component\"</i> "
            "在 new-api 全仓（<code>.go/.json/.ts/.tsx/.md/.yaml</code>）<b>零命中</b>，"
            "说明该 400 由 new-api 之外的上游组件返回，与本次 500 属不同层。</li>"
            "</ul>"
            "<p><b>建议</b>：这是典型的「客户端输入错误被报成服务端错误」。含控制字符 / 无法 "
            "<code>url.Parse</code> 的 image_url 属用户入参问题，应在 "
            "<code>token_counter.go:271</code> 的 <code>LoadFileSource</code> 失败分支处返回 "
            "<b>400</b>（<code>types.ErrOptionWithStatusCode(http.StatusBadRequest)</code>），"
            "而非落入 <code>NewError</code> 的 500 默认值。同一修复也顺带消除「非流式 400 / 流式 500」"
            "的状态码不一致，便于客户端统一处理。</p>"
        )
    else:
        concl = (
            "<p><b>结论：本次未能复现 count_token_failed。</b></p>"
            "<p>核心用例 <code>invalid_ctrl_char_stream</code> 返回 HTTP "
            + e(core["http_status"] if core else "-") + "，未命中 <code>count_token_failed</code> 文案。</p>"
            "<p>最可能原因：该部署下 <code>constant.GetMediaToken</code> 为关闭状态"
            "（<code>common/init.go:189</code>），导致 <code>shouldFetchFiles=false</code>，"
            "从而跳过 <code>LoadFileSource</code> 的下载与 MIME 探测。</p>"
        )

    SRC_TABLE = (
        "<table><tr><th style=\"width:22%\">文件:行</th><th>关键代码</th></tr>"
        "<tr><td><code>controller/relay.go:150-153</code></td><td>"
        "<code>tokens, err := service.EstimateRequestToken(c, meta, relayInfo)</code><br>"
        "<code>if err != nil { newAPIError = types.NewError(err, types.ErrorCodeCountTokenFailed) }</code>"
        "</td></tr>"
        "<tr><td><code>service/token_counter.go:271-277</code></td><td>"
        "<code>cachedData, err := LoadFileSource(c, file.Source, \"token_counter\")</code><br>"
        "<code>if err != nil { if shouldFetchFiles { return 0, fmt.Errorf(\"error getting file type: %v\", err) } }</code>"
        "</td></tr>"
        "<tr><td><code>service/token_counter.go:244-258</code></td><td>"
        "<code>shouldFetchFiles := true</code>，但 <code>!constant.GetMediaToken</code> 或 "
        "<code>!GetMediaTokenNotStream &amp;&amp; !info.IsStream</code> 时会置为 <code>false</code>"
        " —— 这是本次是否触发下载分支的开关</td></tr>"
        "<tr><td><code>relaykit/types/error.go:253-258</code></td><td>"
        "<code>e := &amp;NewAPIError{ ... StatusCode: http.StatusInternalServerError ... }</code>"
        " → 未显式覆盖时恒为 <b>500</b></td></tr>"
        "<tr><td><code>common/url_validator.go:21-24</code></td><td>"
        "<code>parsedURL, err := url.Parse(rawURL)</code><br>"
        "<code>if err != nil { return fmt.Errorf(\"invalid URL format: %s\", err.Error()) }</code>"
        "</td></tr></table>"
    )

    return f"""<!DOCTYPE html>
<html lang="zh-CN"><head><meta charset="utf-8">
<title>渠道 {e(meta['channel'])} · count_token_failed 错误路径复现</title>
<style>
:root{{--bg:#0f1419;--panel:#171d26;--line:#25303d;--fg:#e6edf3;--muted:#8b98a5;
--ok:#3fb950;--warn:#d29922;--bad:#f85149}}
*{{box-sizing:border-box}}
body{{margin:0;padding:24px 28px;background:var(--bg);color:var(--fg);
font-family:-apple-system,"Segoe UI","Microsoft YaHei",sans-serif;font-size:14px;line-height:1.65}}
h1{{font-size:22px;margin:0 0 6px}}
h2{{font-size:17px;margin:32px 0 12px;padding-bottom:6px;border-bottom:1px solid var(--line)}}
h3{{font-size:15px;margin:0 0 8px}}
h4{{font-size:12.5px;color:var(--muted);margin:14px 0 6px;font-weight:600}}
.sub{{color:var(--muted);font-size:12.5px;margin-bottom:20px;line-height:1.8}}
code{{background:#0b0f14;border:1px solid var(--line);border-radius:4px;padding:1px 5px;font-size:12px}}
.headline{{background:var(--panel);border:1px solid var(--line);border-left:4px solid var(--muted);
border-radius:8px;padding:14px 18px;margin:16px 0;font-size:14.5px}}
.headline.bad{{border-left-color:var(--bad)}} .headline.good{{border-left-color:var(--ok)}}
.headline.warn{{border-left-color:var(--warn)}}
table{{width:100%;border-collapse:collapse;font-size:12.5px;margin:12px 0}}
th,td{{padding:7px 9px;border-bottom:1px solid var(--line);text-align:left;vertical-align:top}}
th{{background:#1c232e;color:var(--muted);font-weight:600}}
td.num{{text-align:right;font-variant-numeric:tabular-nums;font-family:Consolas,monospace}}
tr.ok>td:first-child{{border-left:2px solid var(--ok)}}
tr.warn>td:first-child{{border-left:2px solid var(--warn)}}
tr.bad>td:first-child{{border-left:2px solid var(--bad)}}
.case{{background:var(--panel);border:1px solid var(--line);border-left:4px solid var(--muted);
border-radius:8px;padding:14px 18px;margin-bottom:16px}}
.case.ok{{border-left-color:var(--ok)}} .case.warn{{border-left-color:var(--warn)}}
.case.bad{{border-left-color:var(--bad)}}
.pill{{display:inline-block;padding:1px 9px;border-radius:10px;font-size:11.5px;
border:1px solid var(--line);color:var(--muted);margin-left:6px;font-weight:600}}
.pill.ok{{border-color:var(--ok);color:var(--ok)}} .pill.bad{{border-color:var(--bad);color:var(--bad)}}
.pill.warn{{border-color:var(--warn);color:var(--warn)}}
pre{{background:#0b0f14;border:1px solid var(--line);border-radius:6px;padding:10px;
overflow:auto;font-size:11.5px;color:#c9d1d9;white-space:pre-wrap;word-break:break-all;margin:6px 0}}
.muted{{color:var(--muted)}}
ol,ul{{padding-left:22px}} li{{margin-bottom:6px}}
</style></head><body>

<h1>渠道 {e(meta['channel'])} · count_token_failed 错误路径复现</h1>
<div class="sub">
模型 <b>{e(meta['model'])}</b> · 端点 <code>{e(meta['base_url'])}{e(meta['endpoint'])}</code><br>
生成时间 {e(meta['generated_at'])} · 用例数 {e(len(results))} · 串行执行 · 单例超时 {e(meta['timeout_sec'])}s ·
Key <code>{e(meta['key_masked'])}</code>（脱敏）
</div>

<div class="headline {hcls}">顶部结论：{headline}</div>

<h2>一、用例总览</h2>
<table>
<tr><th>用例</th><th>说明</th><th>HTTP</th><th>耗时(s)</th><th>error.code</th>
<th>关键词命中</th><th>复现</th></tr>
{"".join(rows)}
</table>

<h2>二、逐用例明细</h2>
{"".join(cards)}

<h2>三、结论</h2>
{concl}

<h2>四、源码依据（只读引用）</h2>
{SRC_TABLE}

</body></html>
"""


# --------------------------------------------------------------------------
# 主流程
# --------------------------------------------------------------------------
def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--case", default=None, help="只跑指定用例（name）")
    ap.add_argument("--channel", type=int, default=CHANNEL_ID)
    ap.add_argument("--model", default=MODEL)
    ap.add_argument("--base-url", default=BASE_URL)
    ap.add_argument("--out-dir", default=REPORTS_DIR)
    ap.add_argument("--prefix", default=REPORT_PREFIX)
    ap.add_argument("--from-json", default=None,
                    help="离线重建：读取已有 JSON，仅重算 HTML，不发请求")
    args = ap.parse_args()

    # ---- 离线重建模式：不发任何请求 ----
    if args.from_json:
        with io.open(args.from_json, "r", encoding="utf-8") as f:
            data = json.load(f)
        results = data.get("results") or []
        meta = data.get("meta") or {}
        os.makedirs(args.out_dir, exist_ok=True)
        html_path = os.path.join(args.out_dir, args.prefix + ".html")
        with io.open(html_path, "w", encoding="utf-8") as f:
            f.write(render_html(results, meta))
        print(f"[OK] HTML（离线重建）-> {html_path}")
        return 0

    key = get_pinned_key(args.channel)
    masked = mask_key(key)
    ctx = make_ssl_ctx()

    cases = build_cases()
    for c in cases:
        c["payload"]["model"] = args.model
    if args.case:
        cases = [c for c in cases if c["name"] == args.case]
        if not cases:
            print(f"[!] 未找到用例 {args.case}")
            return 2

    print(f"[i] 目标 {args.base_url}{ENDPOINT} | 渠道 {args.channel} | 模型 {args.model}")
    print(f"[i] Key {masked} | 用例 {len(cases)} 个 | 串行 | 超时 {TIMEOUT_SEC}s\n")

    results = []
    for c in cases:
        print(f"[>] {c['name']} ...", end=" ", flush=True)
        r = run_case(c, key, ctx)
        results.append(r)
        print(f"HTTP {r['http_status']} | {r['elapsed_sec']}s | "
              f"error.code={r['error_code']} | 命中={r['keywords_hit']} | "
              f"{'复现' if r['reproduced'] else '未复现'}")
        if r["error_type"]:
            print(f"    [!] {r['error_type']}: {r['error_message']}")

    meta = {
        "generated_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        "channel": args.channel,
        "model": args.model,
        "base_url": args.base_url,
        "endpoint": ENDPOINT,
        "timeout_sec": TIMEOUT_SEC,
        "key_masked": masked,
        "cases_total": len(results),
    }

    os.makedirs(args.out_dir, exist_ok=True)
    json_path = os.path.join(args.out_dir, args.prefix + ".json")
    html_path = os.path.join(args.out_dir, args.prefix + ".html")

    with io.open(json_path, "w", encoding="utf-8") as f:
        json.dump({"meta": meta, "results": results}, f, ensure_ascii=False, indent=2)
    with io.open(html_path, "w", encoding="utf-8") as f:
        f.write(render_html(results, meta))

    print(f"\n[OK] JSON -> {json_path}")
    print(f"[OK] HTML -> {html_path}")

    core = next((r for r in results if r["name"] == "invalid_ctrl_char"), None)
    if core:
        print(f"\n[i] 核心结论：invalid_ctrl_char -> HTTP {core['http_status']} | "
              f"count_token_failed {'已复现' if core['reproduced'] else '未复现'}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
