---
name: newapi-admin-log-fetcher
description: NewAPI 管理员专属日志检索与流量排查规范。从系统环境变量获取管理员访问Token/PAT，通过占位格式或多维参数精准刷取指定用户、渠道、令牌、分组及时间段内的调用日志并输出统计分析。
---

# NewAPI 管理员专属日志检索与排查规范 (NewAPI Admin Log Fetcher)

本技能专为管理员提供针对 NewAPI 聚合中转网关的日志全量检索、流量下钻与异常定位能力。
支持通过 **占位符格式** 或 **CLI 离散参数**，根据 **用户**、**渠道**、**令牌**、**分组**、**模型** 及 **自定义时间窗口** 进行高效批量刷取，并自动汇总耗时、Token 消耗与调用分布。

---

## 一、核心工作机制与安全合规

1. **凭据安全读取（禁止硬编码）**：
   - 工具自动按以下优先级检测并读取管理员凭据：
     `$env:NEWAPI_ADMIN_ACCESS_TOKEN` -> `$env:NEWAPI_PAT` -> `$env:NEWAPI_TOKEN` -> 当前工作区 `.env`；
   - 绝不在命令输出、日志或最终汇报中打印未脱敏的完整凭据。

2. **接口规范与权限要求**：
   - 底层请求 NewAPI 后台标准管理接口：`GET /api/log/`；
   - 要求所配置的访问 Token 对应具有 `Admin` 或 `Root` 角色的账号（可在 NewAPI 控制台「个人设置」->「个人访问令牌 (PAT)」或登录 Session 中获取）。

3. **智能时间解析**：
   - **相对时间（易读推荐）**：支持 `--since 30m`（最近30分钟）、`--since 1h`（最近1小时）、`--since 24h`（最近24小时）、`--since 7d`（最近7天）；
   - **绝对时间**：支持 `--start "2026-10-18 00:00:00" --end "2026-10-18 23:59:59"`，脚本自动转译为 Unix 秒级时间戳。

---

## 二、标准化工具入口与使用规范

核心工具脚本路径：
`C:\Users\28067\.dsh\skills\newapi-admin-log-fetcher\scripts\log_fetcher.py`

### 1. 占位语法检索模式 (`--query` / `-q`) ★推荐
支持将所有过滤条件集成在一个占位表达式中：
```powershell
python C:\Users\28067\.dsh\skills\newapi-admin-log-fetcher\scripts\log_fetcher.py `
  --url "https://pinducloud.com.cn" `
  --query "{channel=252, time=24h, model=kimi-k3}"
```

**支持的占位字段映射表**：
| 占位字段 Key | 缩写别名 | 说明 | 示例 |
| :--- | :--- | :--- | :--- |
| `channel` | `c`, `channel_id` | 渠道 ID | `channel=252` |
| `user` | `u`, `username` | 用户名 | `user=root` |
| `token` | `t`, `token_name` | 令牌名称 | `token=dev-key` |
| `group` | `g` | 分组名称 | `group=vip` |
| `model` | `m`, `model_name` | 请求模型名 | `model=kimi-k3` |
| `time` | `since` | 相对时间跨度 | `time=1h`, `time=7d` |
| `start` / `end` | - | 绝对起止时间 | `start=2026-10-18 00:00` |
| `type` | - | 日志类型 | `type=2` (1:充值, 2:消费) |

---

### 2. 经典参数组合检索模式

#### ① 刷取指定渠道最近 1 小时的所有调用日志
```powershell
python C:\Users\28067\.dsh\skills\newapi-admin-log-fetcher\scripts\log_fetcher.py `
  --url "https://pinducloud.com.cn" `
  --channel 252 `
  --since 1h `
  --limit 100
```

#### ② 刷取指定用户在指定分组下的消费记录
```powershell
python C:\Users\28067\.dsh\skills\newapi-admin-log-fetcher\scripts\log_fetcher.py `
  --url "https://pinducloud.com.cn" `
  --user "alice" `
  --group "vip" `
  --since 24h
```

#### ③ 检索特定令牌名称在特定时间段的调用并导出 JSON
```powershell
python C:\Users\28067\.dsh\skills\newapi-admin-log-fetcher\scripts\log_fetcher.py `
  --url "https://pinducloud.com.cn" `
  --token-name "test-token-01" `
  --start "2026-10-18 00:00:00" `
  --end "2026-10-18 18:00:00" `
  --out "D:\AI接入测试平台\token_logs.json"
```

#### ④ 离线/本地功能验证
```powershell
python C:\Users\28067\.dsh\skills\newapi-admin-log-fetcher\scripts\log_fetcher.py --self-test
```

---

## 三、与三子代理协作流程

1. **主 Agent 调度**：
   - 从用户对话中提取过滤维度（用户/渠道/令牌/分组/时间段）；
   - 提示词规范化后派发给【数据查询子代理 (Data Query Subagent)】。
2. **数据查询子代理执行**：
   - 运行 `log_fetcher.py` 采集数据并捕获 Markdown 表格与核心统计指标；
   - 如发现高延迟、大 Token 或错误码异常，进一步提取对应 `request_id` 进行链路下钻。
3. **自动化与办公执行子代理对接（可选）**：
   - 若用户需要生成“某渠道/用户周度调用分析报表”或 Excel 透视表，数据查询子代理使用 `--out` 导出 JSON，交由办公子代理生成 Excel/Word 报告交付。
