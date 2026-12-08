---
name: newapi-admin-channel-router
description: NewAPI 管理员专属渠道直连与占位自动填充规范。从系统环境变量获取管理员Token并校验权限，根据目标渠道号与模型名自动动态填充拼装Key与占位符，无缝联动准入与回放测试套件。
---

# NewAPI 管理员专属渠道直连与测试联动指南 (NewAPI Admin Channel Router & Test Harness)

本规范专用于解决以下典型业务痛点：
- **场景**：目标渠道属于其他租户/用户的专属分组（例如 `vip_group`），管理员账号**没有该分组**，且**绝对不能擅自修改渠道的原有分组**；
- **目标**：管理员使用自身 Token，通过 NewAPI 内置的特权机制（Key 后缀 Pin 机制 `sk-xxx-<ChannelId>`），**绕过分组匹配强行指定并直通该渠道**；
- **自动化集成**：无需在每个测试脚本中手动写死 Key 或重复预填充，通过占位符与环境包装器一键分发执行。

---

## 一、核心工作机制与安全原则

1. **管理员权限验证（安全铁律）**：
   - 必须通过系统环境变量获取凭据，**严禁硬编码真实 Token**：
     - 识别顺序：`$env:NEWAPI_ADMIN_KEY` -> `$env:NEWAPI_ADMIN_TOKEN` -> `$env:NEWAPI_KEY` -> `$env:API_KEY`；
   - 调用前可通过内置探针向 `/api/channel/?p=0&page_size=1` 发起轻量鉴权探测，确保 Token 所属用户具备管理员权限（若非管理员，NewAPI 会直接拦截返回 403 `普通用户不支持指定渠道`）。

2. **动态渠道 Pin 构造**：
   - 提取管理员基础 Token（自动剥离可能存在的历史 `-<数字>` 后缀）；
   - 格式化生成目标渠道专属调用凭据：`sk-AdminKeyBody-<ChannelId>`。

3. **双模式占位符自动解析**：
   - **参数占位模式**：在 CLI 命令中支持直接写 `{channel_id}`、`{model}`、`{pinned_key}`、`{base_url}` 等动态占位符，由包装器自动计算替换。
   - **环境预注入模式**：自动将目标渠道拼装好的 `API_KEY` / `OPENAI_API_KEY`、`MODEL_NAME`、`TARGET_CHANNEL_ID`、`GATEWAY_URL` 注入到子测试进程环境中，现存测试套件（`api_compat_probe.py`、`replay_bench` 等）**无需做任何代码修改**即可直接继承运行。

---

## 二、标准化工具入口与使用规范

工具脚本已固化在标准目录：
`C:\Users\28067\.dsh\skills\newapi-admin-channel-router\scripts\channel_router.py`

### 1. 快速生成指定渠道的 Pinned Key
```powershell
python C:\Users\28067\.dsh\skills\newapi-admin-channel-router\scripts\channel_router.py --channel 7 --model "gpt-4o"
# 输出示例: sk-adminsecret123456-7
```

### 2. 导出/检查测试环境变量 (--export-env)
```powershell
python C:\Users\28067\.dsh\skills\newapi-admin-channel-router\scripts\channel_router.py --channel 7 --model "gpt-4o" --url "http://127.0.0.1:3001" --export-env
# 输出:
# API_KEY=sk-adminsecret123456-7
# OPENAI_API_KEY=sk-adminsecret123456-7
# MODEL_NAME=gpt-4o
# TARGET_CHANNEL_ID=7
# GATEWAY_URL=http://127.0.0.1:3001
# OPENAI_BASE_URL=http://127.0.0.1:3001/v1
```

### 3. 一键包装测试脚本联动 (--wrap-cmd) ★推荐
**免除手动预填充**，后续测试命令中的占位符（如 `{pinned_key}`、`{model}`、`{base_url}`）将被自动替换，并且测试脚本直接享有注入好的环境变量：

#### ① 联动兼容性探针套件 (`compatibility_suite/api_compat_probe.py`)：
```powershell
python C:\Users\28067\.dsh\skills\newapi-admin-channel-router\scripts\channel_router.py `
  --channel 7 `
  --model "gpt-4o" `
  --url "http://127.0.0.1:3001" `
  --verify `
  --wrap-cmd python compatibility_suite/api_compat_probe.py --url "{base_url}" --key "{pinned_key}" --model "{model}"
```

#### ② 联动回放与并发压测套件 (`replay_bench`)：
```powershell
python C:\Users\28067\.dsh\skills\newapi-admin-channel-router\scripts\channel_router.py `
  --channel 7 `
  --model "kimi-k3" `
  --url "http://127.0.0.1:3001" `
  --wrap-cmd python replay_bench/kimi_k3_sep2_replay_bench.py inputs/issue1_error_case1.json --concurrency 3 --repeat 5
```

---

## 三、主 Agent 与测试子代理调度范式

当需要对特定渠道发起准入或专项评测时：

1. **主 Agent 决策**：
   - 获取用户指定的目标渠道 ID 和模型名称；
   - 提示词中明确告知测试子代理：使用 `newapi-admin-channel-router` 进行通道穿透与命令包装，严禁明文暴露 API Key。

2. **测试子代理执行**：
   - 直接通过 `--wrap-cmd` 执行测试命令；
   - 保留原始返回的状态码、渠道转发特征与延迟数据；
   - 将最终测试证据链反馈给主 Agent，主 Agent 汇总输出汇报。
