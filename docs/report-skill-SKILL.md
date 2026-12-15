---
name: pindu-test-report
description: 生成「品度云测试」单页 HTML 报告。用于把接口/模型接入验收的回执（JSON/JSONL）或手写数据，渲染成金总（model-test-report）同款版式：深色顶栏（模型+渠道+时间点）、「品度云测试」大标题、统计条，正文左栏可滚动导航（按测试项分组、逐条可点跳转、状态点），右栏逐项内容（断言、请求体、响应体、关键响应头、矩阵表格、步骤）。当用户要「测试报告」「品度云测试页」「按金总格式出报告」「把回执渲染成网页」时使用。
---

# 品度云测试 · 报告生成

本报告 = **金总 model-test-report 的版式** + 我们的验收数据。

## 交付物形态

单文件 HTML（无外链、无 JS 依赖、双击可开），结构：

```
┌ 顶栏（深色 sticky）：品度云 | <模型> | 渠道 <N> | <起点> 起 · 用时 <S>s
├ 大标题：品度云测试
├ 副行：<网关 /v1> · 生成于 <时间>
├ 统计条：测试项 / 通过 / 未通过 / 记录 / 通过率 / 请求数 / 用时
└ 两栏（左 264px 可滚动导航 · 右 内容）
     左：按测试项分组 → 逐条 `<ID> <标题…>`，前缀状态点（绿通过/橙记录/红未通过），点击跳转
     右：每个测试项一张卡
         <ID> 标题              P0 · requests n        [结论]
         断言判断  ✓/✗ 判据原文
         矩阵（可选）  行=基准，列=协议，格内「非流式/流式」两行
         请求体   POST /v1/...   可滚动 pre
         响应体   HTTP 200       可滚动 pre
         关键响应头  content-type / x-request-id / x-oneapi-request-id / x-ratelimit-* / retry-after / openai-processing-ms
         步骤（多轮用例） ①②③
```

## 用法

```powershell
# 1) 已有回执 → 报告数据（本仓库的两个验收模块）
python ci\report_kit\from_receipts.py `
  --m01 reports\2026-12\166_m01_thinking_result.json `
  --m02 temp\_m02_mock.json `
  --m01-spec ci\cases\m01_thinking.json --m02-spec ci\cases\m02_cache.json `
  -o temp\pindu_report.json

# 2) 报告数据 → HTML
python ci\report_kit\build_report.py --data temp\pindu_report.json `
  --title "品度云测试 · kimi-k3.1-pro" -o reports\2026-12\品度云测试_166.html
```

其它来源只要拼出下面的 JSON，生成器就照做（`from_receipts.py` 只是两个模块的适配器）。

## 数据契约

```jsonc
{
  "meta":  { "model": "kimi-k3.1-pro", "channel": "166",
             "endpoint": "https://pinducloud.com.cn/v1",
             "started": "2026-12-09 16:25:58", "elapsed_sec": 398.6,
             "generated": "2026-12-09 16:25:58", "note": "模块 02 为模拟网关回执" },
  "summary": { "cases": 95, "pass": 66, "fail": 0, "record": 29, "requests": 283, "rate": 69.5 },
  "groups": [{
    "id": "M01", "name": "模块 01 · 思考开关", "note": "",
    "items": [{
      "id": "C01", "title": "Chat 默认：不传任何思考参数",
      "level": "P0", "verdict": "PASS",          // PASS / FAIL / RECORD
      "asserts":  [{ "name": "MUST_200_THINK", "ok": true, "text": "非流式 HTTP 200 think=716字 text=104字" }],
      "matrix":   { "title": "三协议 × 流式", "head": ["基准", "Chat", "Messages", "Responses"],
                    "rows": [{ "label": "W-01 主干", "hint": "冷写 → 热读",
                               "cells": [{ "t": "非流式 通过", "sub": "写256 →读256", "tone": "pass" }, "—"] }],
                    "note": "" },
      "request":  { "method": "POST", "url": "/v1/chat/completions", "body": { } },
      "response": { "status": 200, "body": { }, "headers": { "x-request-id": "..." } },
      "packets":  [{ "title": "第 2 步 · 命中 · HTTP 200",        // 逐轮原始报文，默认折叠
                     "request": { }, "headers": { }, "response": { } }],
      "steps":    [{ "label": "第 1 步 冷写", "text": "写256 · 读0 · tok=1240" }],
      "note": "", "meta": "requests 2"
    }]
  }]
}
```

要点：
- `summary` 里的 pass/fail/record 由**用例现算**覆盖（回执 counts 按模块算，拼起来会对不上，会出现「记录 -7 / 通过率 107%」）；
- 矩阵格可以是字符串或 `{t, sub, tone}`，`tone` ∈ `pass|record|fail|idle`；
- 请求体/响应体原样塞 JSON，渲染器自动 `JSON.stringify(…,2)` 且限高滚动。

## 硬性格式（用户 2026-12-15 定稿，不要退回旧版）

每个用例、每一轮请求下面必须有**原始报文三件套**，用 `<details>` 折叠：

```
▸ <用例号> · <步骤 label> · HTTP 200
   请求体   完整 JSON（不是用例表重建的壳子；流式请求体含 "stream": true）
   响应头   x-request-id / x-oneapi-request-id / x-ratelimit-* / openai-processing-ms / server
   响应体   完整 JSON；流式的落「带 usage 的那条 SSE 事件」，不要只贴摘要
```

- **不要用 usage 汇总表冒充证据**：`cached_tokens / cache_write_tokens` 必须出现在原始响应体里，让读者自己核对「命中 256、写入 0」；
- 数据来源固定为回执的 `obs.payload`（请求体）、`obs.hdr`（响应头）、`obs.resp`（响应体），脚本侧要把这三个字段写进回执白名单；
- 矩阵（宽表）在上，报文在下：矩阵给结论，报文给证据；
- 报文默认折叠，页面体积大是正常的（95 项 / 900KB 左右）。


## 与 Jenkins 接法

报告作为构建产物归档：

```groovy
publishHTML(target: [allowMissing: true, alwaysLinkToLastBuild: true, keepsAll: true,
                     reportDir: 'results/G14', reportFiles: 'm01_thinking.html',
                     reportName: '模块01 思考开关'])
```

生成器是纯标准库、无网络，执行器只要有 python3 就能跑（`admission_suite` 三件套同理）。

## 踩过的坑

- **统计要自己算**：不要直接展示回执的 `counts`，按 item 汇总；
- **请求体可能不完整**：设计成「优先真实报文（`obs.req`/`obs.body`），没有就按用例表重建并标 `_note`」，别让页面出现 `{}`；
- **响应头要脚本侧落盘**：`_common.py` 的 `KEEP_HEADERS` + `LAST_HEADERS` 已抓取，回执白名单要放 `hdr`，否则渲染端拿不到；
- PowerShell 不支持 `python - <<'PY'` heredoc，补丁脚本写成文件再跑；
- Playwright 截图：页面内先 `click`/`scrollIntoView` 再拍容易拿到全白帧，改成导航时带 `#锚点`，或 `scrollTo(0,0)` 后重拍。
