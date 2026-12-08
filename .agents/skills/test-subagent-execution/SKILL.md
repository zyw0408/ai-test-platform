---
name: test-subagent-execution
description: 测试子代理执行规范与操作指南。用于大模型API接口兼容性测试、缓存写入/命中/档位验收、探针诊断、高并发压测、长工具回放及思考块泄漏排查。
---

# 测试子代理执行指南 (Test Subagent Execution Guide)

测试子代理专职执行大模型接口评测、兼容性准入检查、高并发性能压测与缺陷复现。

---

## 一、核心铁律：测试前置拦截与确认机制（Mandatory Gate）★关键

为防止无目标盲测、配置漂移以及无效的压测请求，测试子代理必须严格遵循以下前置拦截与确认准则：

1. **未知模型名称/渠道号严禁直接测试**：
   - 当**模型名称（Model Name）** 或 **渠道号（Channel ID）** 未知、缺失或模糊不清时，**绝对禁止直接发起任何全量兼容性测试或压测脚本**！
   
2. **两阶段前置确认与预检路径**：
   - **路径 A（PAT 令牌渠道与模型预检探活）**：
     - 若已知渠道号但未知支持的模型，或需要验证该渠道当前是否真正通畅，必须先通过管理员 PAT 令牌对该渠道进行预检：
       ```powershell
       # 预检渠道详情、抓取该渠道支持的模型列表并探测连通性
       python C:\Users\28067\.dsh\skills\newapi-admin-channel-router\scripts\channel_router.py `
         --channel <CHANNEL_ID> `
         --url "<GATEWAY_URL>" `
         --model "<MODEL_NAME>" `
         --precheck
       ```
     - 预检通过标准：渠道状态为启用、模型被渠道包含、1-token 极简探活成功返回 HTTP 200。未调通前严禁发起后续大批量测试。
   - **路径 B（前置交互询问确认）**：
     - 若模型名称、渠道号未明确提供，或渠道预检失败/返回多个候选模型时，必须在模型正式测试前**主动向用户进行询问确认**，明确核实【模型名称】与【目标渠道号】，得到用户明确答复或授权后再启动评测。

---

## 二、平台核心测试套件概览

本项目平台基于 Python 3 标准库构建，核心入口如下：

> **解释器一律用 `python`（D:\python\python.exe）**。`python3` 是 WindowsApps 存根，会直接失败。

1. **兼容性测试探针 (`compatibility_suite/api_compat_probe.py`)**：
   - 快速自测（离线模拟，无需网络）：
     ```bash
     python compatibility_suite/api_compat_probe.py --self-test
     ```
   - 全量接口兼容性测试（涵盖 30 例探针：HTTP 状态码、SSE 数据流、Thinking 思考块规范、Tool Calls 规范等）：
     ```bash
     python compatibility_suite/api_compat_probe.py --url "$GATEWAY_URL" --key "$API_KEY" --model "$MODEL_NAME"
     ```
   - 配合渠道路由与自动预检联动执行：
     ```powershell
     python C:\Users\28067\.dsh\skills\newapi-admin-channel-router\scripts\channel_router.py `
       --channel <CHANNEL_ID> `
       --model "<MODEL_NAME>" `
       --url "<GATEWAY_URL>" `
       --precheck `
       --wrap-cmd python compatibility_suite/api_compat_probe.py --url "{base_url}" --key "{pinned_key}" --model "{model}"
     ```

2. **高并发与长工具调用压测 (`replay_bench/kimi_k3_sep2_replay_bench.py`)**：
   - 针对超长工具 arguments (32k+)、并发延迟与 EOS 规范进行回放：
     ```bash
     python replay_bench/kimi_k3_sep2_replay_bench.py inputs/issue1_error_case1.json --bust-cache --force-long-tool-args --concurrency 3 --repeat 10
     ```

3. **思考块泄漏排查**：
   - `check_thinking_blocks.py` **已不存在**（旧文档死引用）。
   - 改用 `scripts/json_cn_*` 系列或 `scripts/replay_evidence_jsonl.py` 解析抓包，检索 SSE 流中的 `<thought>` / `reasoning_content` 泄漏。

4. **Kimi-k3 官方三套件 (`kimi_k3_suite/kimi-k3/`)**：
   - `test_functional.py`（指导文档功能自测）、`test_kimi_k3_models.py`（完整功能检测）、`test_kimi_k3_perf_32k.py`（32k 长文压测）。先 `--dry-run` 看计划，真跑必须 `--yes` 且用户明确要求。

5. **缓存写入与档位验收 (`scripts/pindu_cache_write_test.py`)**：
   - 三协议 × 流式/非流式 × 5m/1h 两档 = 12 场景，每场景**三轮**（冷写 → 热读 → 热读热写）。
   - **详细规范见第四章**，含最小缓存块门槛、判定口径与已知坑，执行前必读。
   - 快速离线自检：
     ```bash
     python scripts/pindu_cache_write_test.py --self-test
     ```

> `TokenHub-Vendor-Verifier-main/` 与 `kimi-k3准入测试/pipeline_runner.py` **均已不存在**，别再引用。

---

## 三、测试规范与合规红线

1. **安全与密钥规范**：
   - **绝对禁止**将真实 API Key、Token 密码写入任何脚本、提交记录或生成的报告文本中。
   - 所有密钥统一通过环境变量（如 `$env:NEWAPI_ADMIN_KEY` 或 `$API_KEY`）或脱敏包装器进行注入。

2. **报告归档与命名规范**：
   - 所有生成的测试报告统一存放于 `reports/<YYYY-MM>/` 目录下（按年月分目录，如 `reports/2026-11/`）。
   - 文件名必须严格遵循 `<渠道名或纯数字渠道号>_<测试项>.html` 标准格式，严禁添加"精简版""完美版""最终版"等主观修饰别称。
   - 临时数据 JSON 可放 `reports/` 根目录，正式 HTML 报告必须进年月子目录。

3. **报告真实性与证据链**：
   - 任何异常报错（如 HTTP 4xx/5xx、SSE chunk 畸变、字段缺失），必须保留原始报文片段与状态码。
   - 给出清晰的统计数据：总测试用例数、通过率、P50/P90/P99 响应延迟、失败原因分类。

4. **执行结果向主模型反馈格式**：
   - 测试执行完毕后，向主模型返回标准结构：
     - **预检结果**：渠道状态、模型支持度、探活延迟。
     - **测试目标与配置**：被测模型、网关、并发数、轮次。
     - **指标概览**：Success Rate、Average Latency、Throughput。
     - **发现问题清单**：协议偏离点、违规状态码、畸变 Chunk。
     - **诊断建议**：直接针对被测网关或模型适配层提出修复建议。

---

## 四、缓存写入功能测试专章（Cache Write Verification）★

> 适用于验证上游是否真实建立缓存、命中是否稳定、5m/1h 档位是否生效、是否存在重复计费。
> 主脚本 `scripts/pindu_cache_write_test.py`，凭据模块 `scripts/site_creds.py`。

### 4.1 三轮测试设计

| 轮次 | 动作 | 验证目标 |
| :--- | :--- | :--- |
| 第 1 轮 | 冷写（全新随机前缀） | 上游是否真的建立缓存：`cache_write_tokens > 0` |
| 第 2 轮 | 按档位等待 → 热读（同前缀重放） | 能否命中：`cached_tokens > 0` |
| 第 3 轮 | 热读之后**立即**再发一次（同前缀） | 连续命中且**不重复计费** |

**第三轮必须是"紧接热读"的串行请求，不能延后批量发**。曾因把第三轮放在所有场景热读结束后统一发出，5m 场景被 1h 场景的 300s 等待拖后，`warm2_gap_seconds` 实测 301s，第三轮退化成又一次冷启动。现已并入 `work_warm()` 内紧接 `do_warm()` 串行调用。

### 4.2 标准执行流程

```powershell
# 0. 离线自检（不联网，27 项断言）
python scripts/pindu_cache_write_test.py --self-test

# 1. 前置探针：确认最小缓存块门槛 + 各协议是否有路由（脚本名带 369 但通用，
#    渠道号与模型名都是参数）
python scripts/_probe_369_preflight.py <渠道号> <模型名>

# 2. 单场景冒烟（约 10 秒）
python scripts/_smoke_cache_write_v2.py <渠道号> <模型名>

# 3. 正式测试（12 场景 × 3 轮 = 36 请求，约 5-6 分钟）
python scripts/pindu_cache_write_test.py `
  --channels <渠道号> --model <模型名> `
  --only field --workers 12 --ttls 5m 1h --wait-1h 300 `
  --prefix-tokens 900 --max-out 64 `
  --out reports/_pindu_cache_write_<渠道号>_v2.json

# 4. 分析（三个通用脚本，参数都是渠道号）
python scripts/_judge_v2_generic.py <渠道号>   # 逐场景三轮明细 + 命中/重复写入/读>写/双口径
python scripts/_judge_tier_v2.py <渠道号>      # 按请求 TTL 核验头/body 档位是否生效
python scripts/_check_gap_v2.py <渠道号>       # Date 头算实测间隔，识别「1h 降级却仍命中」
```

主脚本参数：`--channels` `--model` `--only {field,mode,all}` `--workers` `--ttls` `--wait-1h` `--prefix-tokens`（默认 513）`--max-out`（默认 64）`--no-warm2` `--out` `--self-test`。

### 4.3 最小缓存块门槛（★最容易误判的坑）

**部分上游存在硬性最小缓存块，输入不够会导致冷写为 0，看起来像"缓存功能坏了"，实为没够着门槛。**

| 上游 | 最小块 | 513 token 输入 | 建议 `--prefix-tokens` |
| :--- | :--- | :--- | :--- |
| `modelservice.jdcloud.com`（京东云 369/436） | **512** | 冷写 **0**（总输入 440–507） | **900** |
| `platform.shuyanai.com`（数言 421/424/322） | 无硬门槛 | 冷写 384–512 正常 | 513 可用 |
| `alb.alphaic.cn`（331） | 无硬门槛 | 正常 | 513 可用 |

京东云阶梯实测：513→0／700→512／900→512／1200→512／1600→1024。

**出现「多场景冷写为 0」时，必须先探门槛再判渠道故障。**探针：`_probe_436_write_threshold.py`（阶梯）、`_probe_369_preflight.py`（定值+路由）。

### 4.4 判定口径（★不可妥协）

**① 1h 档是否生效**

```
生效 = 响应头 Msh-Usage-Cache-Write-Tokens-1h > 0
     或 usage.cache_creation.ephemeral_1h_input_tokens > 0
```

**「等 300s 后仍命中」绝不可作为 1h 生效证据。**京东云 5m 桶实测存活超过标称 300 秒（369/436 均 301–302s 后仍命中）。用宽松口径会把「1h 降级为 5m」误判为通过——本项目曾因此发出一版错误结论并事后推翻。

**② 总输入口径**

Messages 协议的 `input_tokens` **只报未命中且未写入的净增量**，必须补齐：

```
总输入 = input_tokens + cache_read_input_tokens + cache_creation_input_tokens
```

漏加 `cache_creation_input_tokens` 会造出「写入 > 总输入」的假矛盾，这正是某份整改报告 P1-02 指控的成因。脚本 `cache_view()` 已处理。同一前缀控制变量探针实测：六臂总输入极差仅 1 token，说明协议/流式形态本身不造成差异，短前缀的随机文本才是主因。

**③ 判定态**

| 判定 | 含义 |
| :--- | :--- |
| `ok` | 档位正确、命中正常 |
| `warn` | 有瑕疵但功能可用（头缺失 body 正确 / 标签错位 / 无计量头） |
| `bad` | 明确缺陷（1h 降级、档位错位、重复计费） |
| `config` | 请求失败且属**测试参数**问题（如 `max_output_tokens` 触上游下限） |
| `unproven` | 头与 body 两侧都无档位证据 → 判「无法取证」而非「未生效」 |
| `unsupported` | 该协议在此渠道无路由（400 + `request_path`） |

### 4.5 已知坑

**坑 1：自行 import 主脚本必须覆盖 `T.MODEL`**

`build()` 内部用模块级常量 `MODEL`（默认 `kimi-k3.1-pro`）。命令行 `--model` 会正确覆盖，但自写探针脚本 `import pindu_cache_write_test as T` **不会继承**：

```python
import pindu_cache_write_test as T
T.MODEL = '<模型名>'      # 必须显式赋值
key = T.pinned_key(T.get_relay_key(), '<渠道号>')
```

不写会导致全部 400 `该key不允许访问该模型`，且 responses 的 400 报文里出现**错误模型名**，极易误判为「该协议无路由」。

**坑 2：`max_output_tokens` 下限**

部分上游要求 `max_output_tokens > 16`，压到 1 会让 Responses 协议全 400。默认 64 是安全值。

另：`max_tokens=1` 时 Messages 流式不产生 `message_delta` 事件，拿不到 `cache_creation`——是协议行为，不是渠道故障。

**坑 3：流式臂可能完全没有计量头**

部分渠道（实测 369）流式响应**不带任何 Msh 头**（不是值为 0，是头根本没透传），此时档位只能看 body；若 body 也无档位（chat 流式），只能判 `unproven`。

**坑 4：responses 400 的两种成因要区分**

- `{"error":{"code":"request_path","message":"No available channel for model X under group ..."}}` → **该协议无路由**（`unsupported`）
- `{"error":{"message":"max_output_tokens must be greater than 16","code":"invalid_request"}}` → **测试参数受限**（`config`）

两者都是 400，但性质完全不同，不能混判。

### 4.6 历史实测基线（可作对照）

| 渠道 | 上游 | 命中(热读/三轮) | 重复计费 | 流式 Msh 头 | 1h 档 | 最小块 |
| :--- | :--- | :--- | :--- | :--- | :--- | :--- |
| 421 | 数言 | 12/12、12/12 | 0 | 0/6 | messages 非流式错位 | 384/512 |
| 424 | 数言 | 9/12、8/12 | **1024 token（33%）** | 6/6 | messages 流式错位 | 256 |
| 436 | 京东云 | 12/12、12/12 | 0 | 6/6 | messages/chat 降级 | **512** |
| 369 | 京东云 | 8/8、8/8（responses 全不通） | 0 | **0/4** | messages/chat 降级 | **512** |

424 另有「读 > 写恒差 +128」的粒度错位与「主口径比计费口径多 7%–11%」的双口径字段（`upstream_usage` / `billing_token_count_basis`）。
421 与 424 共用上游，配置差异仅 `pass_through_body_enabled`（421=true / 424=false）——该字段开启时 responses 走官方原生 usage 结构。

### 4.7 重复计费识别方法

第 2/3 轮的 `cache_write_tokens > 0` 即为**同一前缀被重复按写入计费**。

```
额外写入代价 = Σ(第2轮 write + 第3轮 write)
占比        = 额外写入 / 第1轮冷写总量
```

实测 424 的 4 个场景各重复写 256 token，合计 1024 / 3072 = 33.3%，属真实缺陷；421、436、369 均为 0。
判定表里须同时给出「逐轮 write vs 总输入」与「三轮累计写入」两列，避免只看到单轮而漏判。

### 4.8 报告要求

- 归档 `reports/<YYYY-MM>/<渠道号>_cache_write_3round_test.html`。
- 必备章节：结论总览（含判定态统计）/ 关键发现 / 逐场景明细（**含"总输入"列**）/ 响应头与 usage 原文折叠块 / 复现命令与判定口径。
- 生成器模板：`_gen_report_421_v2.py` / `_gen_report_424_v2.py` / `_gen_report_436_v2.py` / `_gen_report_369_v2.py`，换渠道改文件头 `CH` / `CH_NAME` / `UP` / `MODEL` / `SRC` / `OUT` 即可。
- 自检：`python scripts/_check_html_report.py <报告路径>`（查 None / 模板残留 / 空单元格 / badge 统计）。
