# 缓存写入功能测试脚本包

渠道级「缓存写入 / 命中 / 档位 / 重复计费」测试工具。支持三大协议（Anthropic Messages、OpenAI Responses、OpenAI Chat）× 流式/非流式 × 5m/1h 两档 TTL，每场景三轮（冷写 → 热读 → 热读热写）。

---

## 一、环境要求

- Python 3.9+（本项目在 3.13.15 上验证）
- 仅用标准库，**无需 pip 安装任何第三方包**
- 仅 Windows 需要（`site_creds.py` 会用 `winreg` 读注册表；非 Windows 自动跳过该路径，改走环境变量 / `.secrets/sites.env`）

## 二、凭据配置（必须先做）

脚本**不含任何硬编码凭据**，全部运行时解析。按优先级从高到低：

1. **进程环境变量**
2. **Windows 注册表** `HKCU\Environment`（用户级持久变量）
3. **`.secrets/sites.env`** 文件（放在脚本目录的上一级，即仓库根下）

需要的变量（以国内站为例）：

| 变量名 | 用途 | 示例 |
|---|---|---|
| `PINDU_CN_PAT` | 管理员 PAT，调 `/api/channel/<id>` 查渠道配置 | 28 位字符串 |
| `PINDU_CN_TOKEN` | 测试令牌，`sk-` 开头，调 `/v1/*` 推理接口 | `sk-xxxxx` |

对应其它站点把 `CN` 换成 `GLOBAL` / `VIDEO`。

**PowerShell 设置示例**（当前会话）：

```powershell
$env:PINDU_CN_PAT   = "<你的管理员PAT>"
$env:PINDU_CN_TOKEN = "<你的sk令牌>"
```

或用户级持久化：

```powershell
[Environment]::SetEnvironmentVariable('PINDU_CN_PAT', '<PAT>', 'User')
[Environment]::SetEnvironmentVariable('PINDU_CN_TOKEN', '<TOKEN>', 'User')
```

**自检**：

```powershell
python site_creds.py --self-check
```

## 三、渠道定点路由原理

测试要打到**指定渠道**，不能被网关按权重负载均衡到别的渠道去。做法是把渠道号拼到 key 尾部：

```
PINDU_CN_TOKEN = sk-aaaa...bbbb          （原始测试令牌）
拼装后         = sk-aaaa...bbbb-421      （channel 421）
```

`pindu_cache_write_test.py` 里的 `pinned_key()` 自动完成这件事，无需手工处理。

## 四、快速开始

```powershell
# 1. 离线自检（不联网，验证前缀长度、请求体、判定逻辑）
python pindu_cache_write_test.py --self-test

# 2. 单场景冒烟（约 10 秒，确认凭据与渠道通）
python _smoke_cache_write_v2.py 421 kimi-k3.1-pro

# 3. 正式测试（12 场景 × 3 轮 = 36 请求，约 5-6 分钟）
python pindu_cache_write_test.py `
  --channels 421 --model kimi-k3.1-pro `
  --only field --workers 12 --ttls 5m 1h --wait-1h 330 `
  --prefix-tokens 900 --max-out 64 `
  --out reports/_pindu_cache_write_421_v2.json

# 4. 分析结果
python _judge_v2_generic.py 421     # 逐场景三轮明细
python _judge_tier_v2.py 421        # 档位生效核验
python _check_gap_v2.py 421         # 实测间隔
```

## 五、主脚本参数

| 参数 | 默认 | 说明 |
|---|---|---|
| `--channels` | 必填 | 渠道号，可空格分隔多个 |
| `--model` | `kimi-k3.1-pro` | 模型名，**必须与渠道 `models` 字段一致** |
| `--only` | `field` | `field`（缓存写入，12 场景）/ `mode`（prompt_cache_options 模式）/ `upgrade`（变分支：5m 写 → 同前缀 1h 再写，6 场景）/ `all`（= mode + field） |
| `--workers` | 8 | 并发数 |
| `--ttls` | `5m 1h` | 要测的档位 |
| `--wait-1h` | 330 | 1h 场景的等待秒数（低于 310 会把「5m 桶还没过期」当成 1h 存活） |
| `--prefix-tokens` | 513 | 冷写前缀目标 token 数 |
| `--max-out` | 64 | 输出 token 上限 |
| `--no-warm2` | — | 关闭第三轮（回到两轮模式） |
| `--out` | — | 结果 JSON 路径 |
| `--self-test` | — | 离线自检，不联网 |

> **档位字段按协议归属**：`prompt_cache_options` 是 OpenAI 侧（`/v1/chat/completions`、
> `/v1/responses`）的请求字段。Anthropic Messages 协议里没有这个键（网关 Claude DTO 只认
> `cache_control`），所以 `/v1/messages` 表达 5m/1h 只用
> `cache_control: {"type":"ephemeral","ttl":"5m"|"1h"}`。脚本已按协议分别构造：messages
> 不再携带 `prompt_cache_options`——发了只会被网关静默丢弃，还会让「1h 是谁开的」无法归因。
> 同一前缀混用档位时，**1h 断点必须排在 5m 断点之前**，否则 400。

## 六、输入长度与最小缓存块门槛（重要）

**不同上游有不同最小缓存块门槛，输入太短会导致冷写为 0，看起来像"缓存功能坏了"，实际是没够着门槛。**

实测数据：

| 上游 | 最小块 | 513 token 输入结果 | 建议输入 |
|---|---|---|---|
| `modelservice.jdcloud.com`（京东云） | **512** | 冷写 **0**（总输入 440–507） | **900 token** |
| `platform.shuyanai.com`（数言） | 无硬门槛 | 冷写 384–512 正常 | 513 token 可用 |
| `alb.alphaic.cn` | 无硬门槛 | 正常 | 513 token 可用 |

京东云阶梯实测：

```
目标 513  → 总输入 425-521 → 冷写 0        ← 落在门槛下方
目标 700  → 总输入 576-643 → 冷写 512
目标 900  → 总输入 703-797 → 冷写 512
目标 1200 → 总输入 922-1001 → 冷写 512
目标 1600 → 总输入 1216-1263 → 冷写 1024
```

**遇到「8/12 场景冷写为 0」时，先用 `_probe_436_write_threshold.py` 或 `_probe_369_preflight.py` 探门槛，不要直接判渠道故障。**

## 七、判定口径（必须遵守）

### 1h 档是否生效

```
生效 = 响应头 Msh-Usage-Cache-Write-Tokens-1h > 0
     或 usage.cache_creation.ephemeral_1h_input_tokens > 0
```

**「等过 5m 有效期后仍命中」绝不可作为 1h 生效的证据。** 功能三（`judge_field`）与
功能四（`judge_upgrade`）现在都按这条判：命中只当 **1h 桶存活**的佐证；两侧都没有 1h
档位写入量 → `bad`（静默降级）；头与 usage 两侧都没有任何档位字段 → `unproven`（无法取证）。
等待时长默认 330s，低于 310 会把「5m 桶还没过期」误读成 1h 存活。

原因：京东云等上游的 5m 桶实际存活时间超过标称 300 秒（实测 369/436 都是 301–302 秒后仍命中）。用宽松口径会把「1h 降级为 5m」误判成通过——这个坑本项目已经踩过并推翻过一版报告结论。

### 总输入口径

`Messages` 协议的 `input_tokens` **只报未命中且未写入的净增量**，必须加上缓存部分：

```
总输入 = input_tokens + cache_read_input_tokens + cache_creation_input_tokens
```

漏加 `cache_creation_input_tokens` 会造出「写入 > 总输入」的假矛盾——这正是某份整改报告 P1-02 指控的成因之一。`cache_view()` 已处理此项。

### 判定态

| 判定 | 含义 |
|---|---|
| `ok` | 档位正确、命中正常 |
| `warn` | 有瑕疵但功能可用（如头缺失 body 正确、标签错位） |
| `bad` | 明确缺陷（1h 降级、档位错位、重复计费） |
| `cfg` | 请求未成功，且是**测试参数**问题（如 `max_output_tokens` 触上游下限） |
| `unproven` | 头与 body 两侧都无档位证据，判「无法取证」而非「未生效」 |
| `unsupported` | 该协议在此渠道无路由（400 + `request_path`） |

### 变分支：5m 写入 → 同前缀 1h 再写（`--only upgrade`）

功能三是「同一档位冷写 → 热读」，功能四换的是**档位**，针对的是另一个问题：
**已经有 5m 缓存块时，再以 1h 档写同一前缀，1h 桶到底有没有真的建立？**

```
R1 写入   5m 档写前缀 P            → 建立 5m 块（write_5m.write > 0 才算成立）
R2 再写   同一前缀 P，ttl=1h，紧接着 → 看 1h 证据 / 是否命中 5m 块 / 是否重复计费
R3 复读   同一前缀 P，ttl=1h，等 --wait-1h 秒 → 看 1h 桶是否存活
```

输出落在 `metric3_cache_rewrite_1h`，默认文件 `reports/_pindu_cache_rewrite_1h_<channels>.json`。

判定要点（与功能三同口径）：

1. **1h 建立**只看 R2：`Msh-Usage-Cache-Write-Tokens-1h > 0` 或
   `usage.cache_creation.ephemeral_1h_input_tokens > 0`。
2. **R3 仍命中 ≠ 1h 建立**。上游 5m 桶实测活过 300s，所以「等过 5m 有效期后还命中」只算存活佐证；
   若 R2 没有任何 1h 证据而 R3 仍命中，判「命中的是 5m 桶残留」，不判 1h 生效。
3. **降级 vs 无法取证要分开**：5m 侧有档位证据、1h 侧全无 → `bad`（真降级）；
   头与 usage 两侧**都没有任何档位字段**（如 455 的 chat 协议）→ `unproven`，不能判降级。
4. R1 写入量为 0 → `warn`，先怀疑前缀门槛（加 `--prefix-tokens`），不拿它判 1h。

## 八、已知坑

### 坑 1：自行 import 主脚本时必须覆盖 `T.MODEL`

`build()` 内部用的是**模块级常量 `MODEL`**（默认 `kimi-k3.1-pro`）。命令行 `--model` 会正确覆盖，但自己写探针脚本 `import pindu_cache_write_test as T` 时**不会自动继承**：

```python
import pindu_cache_write_test as T
T.MODEL = 'kimi-k3'          # 必须显式写！否则会用默认 kimi-k3.1-pro
key = T.pinned_key(T.get_relay_key(), '369')
```

不写会导致所有请求 400 `该key不允许访问该模型`，而且 responses 的 400 报文里会出现错误的模型名，容易被误判成「该协议无路由」。

### 坑 2：`max_output_tokens` 最小值

部分上游要求 `max_output_tokens > 16`。把 `--max-out` 压到 1 会让 Responses 协议全部 400。默认 64 是安全值。

另外 `max_tokens=1` 时 Messages 流式不会产生 `message_delta` 事件，导致拿不到 `cache_creation`——输出过小时 usage 会缺失，这是协议行为不是渠道故障。

### 坑 3：流式臂可能完全没有计量头

部分渠道（实测 369）流式响应**不带任何 Msh 头**，此时档位只能从 body 判断。若 body 也无档位字段（如 chat 协议流式），就只能判 `unproven`，不能判 `bad`。

## 九、文件清单

### 核心（必需）

| 文件 | 行数 | 作用 |
|---|---|---|
| `pindu_cache_write_test.py` | 1115 | **主测试脚本**。三轮测试、三协议构造、usage 解析、判定 |
| `site_creds.py` | 238 | 凭据解析（环境变量 → 注册表 → `.secrets/sites.env`） |

这两个文件放同一目录即可运行。

### 前置探针

| 文件 | 作用 |
|---|---|
| `_probe_369_preflight.py` | 探最小缓存块门槛 + 各协议是否有路由（改渠道号/模型名即可复用） |
| `_probe_436_write_threshold.py` | 阶梯探最小缓存块（513/700/900/1200/1600） |
| `_probe_436_verify_hdr.py` | 验证响应头里 Msh 字段是否存在 |
| `_probe_436_ttl_vs_length.py` | 对照不同输入长度下 1h 档是否降级 |
| `_probe_same_prefix_6arms.py` | 六臂共用同一前缀，验证协议/流式形态对输入 token 的影响 |
| `_probe_maxout_usage.py` | 六臂各 1 冷写，验证指定输出上限下能否拿到 usage |

### 冒烟与调试

| 文件 | 作用 |
|---|---|
| `_smoke_cache_write_v2.py` | 单场景三轮冒烟（约 10 秒） |
| `_dump_arm_raw.py` | 单臂原始 SSE 事件级 usage dump |
| `_selfcheck_warm2_orchestration.py` | mock 编排自检（零网络，验证三轮时序） |

### 结果分析

| 文件 | 用法 | 作用 |
|---|---|---|
| `_judge_v2_generic.py` | `<渠道号...>` | 逐场景三轮明细 + 命中/重复写入/读>写/双口径汇总 |
| `_judge_tier_v2.py` | `<渠道号...>` | 按请求 TTL 核验头/body 档位是否生效 |
| `_check_gap_v2.py` | `<渠道号...>` | 由响应头 `Date` 算实测间隔，识别「1h 降级却仍命中」 |
| `_check_html_report.py` | `<html路径>` | 报告自检（None / 模板残留 / 空单元格 / badge 统计） |

分析脚本默认读 `../reports/_pindu_cache_write_<渠道号>_v2.json`。

### 报告生成器（可选）

`_gen_report_421_v2.py`、`_gen_report_424_v2.py`、`_gen_report_436_v2.py`、`_gen_report_369_v2.py`

每个渠道一份，结构一致（结论总览 / 关键发现 / 逐场景明细 / 原文折叠块 / 复现命令）。换渠道时改文件头的 `CH` / `CH_NAME` / `UP` / `MODEL` / `SRC` / `OUT` 即可。

## 十、输出数据结构

```json
{
  "meta": {
    "channels": [421], "model": "kimi-k3.1-pro", "gateway": "https://pinducloud.com.cn",
    "prefix_tokens": 900, "max_out": 64, "rounds": 3,
    "started_at": "2026-11-17T13:24:45", "finished_at": "2026-11-17T13:29:54"
  },
  "metric1_mode_validation": [],
  "metric2_cache_write_fields": [
    {
      "protocol": "messages", "arm": "STREAM", "ttl": "5m", "stream": true,
      "cold":  { "status_code": 200, "headers": {...}, "header_5m": "512",
                 "header_1h": "0", "usage": {...}, "cache": {...} },
      "warm":  { ... },    // 第 2 轮 热读
      "warm2": { ... },    // 第 3 轮 热读热写
      "judge": { "level": "ok", "verdict": "...", "w2_read": 512, "w2_write": 0 }
    }
  ]
}
```

`cache` 字段：`{write, read, prompt, output, hit_rate}`

## 十一、典型判定速查

| 现象 | 含义 | 处理 |
|---|---|---|
| 冷写全 0 | 输入低于最小缓存块门槛 | 加大 `--prefix-tokens` |
| 冷写 0 且 HTTP 400 `该key不允许访问该模型` | 模型名不匹配 | 核对渠道 `models` 字段 |
| HTTP 400 `request_path` + `No available channel` | 该协议无路由 | 换协议或联系渠道侧 |
| HTTP 400 `max_output_tokens must be greater than 16` | 输出上限太小 | 提高 `--max-out` |
| 热读 0 且热写 > 0 | 命中失败且重复计费 | 记录为缺陷 |
| 读 > 写（差值恒定） | 读写粒度不同 | 记录，非必然缺陷 |
| 1h 场景头 `-1h=0` | 1h 降级为 5m | 判 `bad`，勿用「仍命中」辩解 |
| 流式无任何 Msh 头 | 计量头未透传 | 档位改看 body；body 也无则 `unproven` |
