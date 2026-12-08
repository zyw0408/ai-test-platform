---
name: newapi-collector-locator
description: NewAPI 数据采集、Token 权限流量监控、Request 定位与异常排查规范。专供数据查询与分析子代理使用。
---

# NewAPI 数据采集与流量定位规范 (NewAPI Collector & Locator)

本规范指导数据分析子代理（子 Agent 2）针对 NewAPI 聚合中转网关进行高效的数据抓取、日志检索与调用链路定位。

## 一、核心接口清单 (OpenAPI 规范)

NewAPI 管理端通常暴露以下标准 REST 接口（需传入管理员 Token 或对应用户令牌：`Authorization: Bearer <NEWAPI_TOKEN>`）：

1. **日志查询接口**：`GET /api/log`
   - **核心查询参数**：
     - `p`: 分页页码 (从 0 或 1 开始，视具体版本)
     - `page_size`: 每页条数 (建议 50~100)
     - `token_name`: 按令牌名称筛选
     - `model_name`: 按请求模型名称筛选 (如 `gemini-3.8-flash-high`)
     - `start_timestamp`: 起始 Unix 时间戳 (秒)
     - `end_timestamp`: 截止 Unix 时间戳 (秒)
     - `type`: 日志类型 (1: 充值, 2: 消费/调用)
     - `channel`: 渠道 ID
     - `username`: 用户名
2. **渠道状态与健康度**：`GET /api/channel`
   - 提取上游渠道的响应延迟、测试状态、可用余额与权重配置。
3. **令牌管理与权限**：`GET /api/token`
   - 获取各 Token 的额度、已用额度、模型限制白名单与过期时间。

## 二、数据采集与请求定位工作流

### 1. 抓取与下钻三步法
1. **宏观过滤**：
   - 优先通过 `model_name` + `start_timestamp`/`end_timestamp` 缩小排查窗口。
   - 若用户提供了具体 Token 名称或渠道 ID，带入参数以减少传输报文体积。
2. **定位关键指标**：
   - `use_time`: 请求耗时 (毫秒)，识别长耗时调用与卡顿。
   - `prompt_tokens` / `completion_tokens`: 识别超大入参或超长输出。
   - `quota`: 扣费额度是否异常。
   - 状态码与异常报文：检查上游是否返回 `429 (Rate Limit)`、`500 (Internal Error)` 或 `504 (Gateway Timeout)`。
3. **流量异常特征提取**：
   - **思考块泄漏**：检查 `completion` 中是否含有未过滤的 `<think>` 标签。
   - **空 finish_reason**：SSE 流式中断或客户端提前关闭连接。
   - **工具调用超大入参**：检测 arguments 超过 32k 导致上游解析崩溃的样本。

## 三、数据输出与报告规范

1. **脱敏第一**：
   - 输出或保存样本数据时，必须对真实 API Key、用户真实电话/邮箱等敏感字段进行掩码处理 (`sk-***`)。
2. **结构化呈现**：
   - 数据聚合后，优先输出 Markdown 统计表格（包含：请求时间、模型、耗时、Prompt Tokens、Completion Tokens、状态码/上游渠道）。
   - 若需要归档为 Excel 或深入透视，将清洗后的 JSON 传递给【自动化与办公执行子代理】。
