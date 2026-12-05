# pindu_<渠道号>_cache_write_test · 脚本说明

> 缺陷单来源：kimi-k3.1-pro 渠道 432 / 421 / 424，三个问题——非法 `prompt_cache_options.mode` 未被 400 拒绝、
> 流式请求响应缺 `cache_write_tokens`、删除 `stream` / `stream_options` 后才「正常」。

## 一、两个正式脚本（唯一入口）

| 用途 | 路径 |
| :--- | :--- |
| 测试执行（跑数据） | `scripts/pindu_cache_write_test.py` |
| 报告生成（出 HTML） | `scripts/gen_pindu_cache_write_report.py` |

### 1. `scripts/pindu_cache_write_test.py`

三个功能：

- **功能一 · 渠道选择**：多渠道批量测，或单渠道单独测（`--channels`）。
- **功能二 · 参数放行**（每渠道 7 项，全并发）：
  `messages.implicit→200`、`responses.implicit→200`、`responses.readonly→400`、`responses.bogus_mode→400`、
  `chat.implicit→200`、`chat.readonly→400`、`chat.bogus_mode→400`。
  **Messages 协议只测「正常请求 200 放行」**，理由见下。
- **功能三 · 缓存写入**：三协议 × 流式/非流式 × 5m/1h 双档位，冷写→热读，落全量响应头与 usage 原文。

```powershell
# 全量（3 渠道：功能二 21 项 + 功能三 72 项 = 93 项）
python scripts\pindu_cache_write_test.py --channels 421 424 432 --workers 24 --repeat 2 --ttls 5m 1h --wait-1h 300

# 单渠道
python scripts\pindu_cache_write_test.py --channels 432 --workers 24 --repeat 2 --ttls 5m 1h --wait-1h 300

# 只跑功能二 / 只跑功能三
python scripts\pindu_cache_write_test.py --channels 432 --only mode
python scripts\pindu_cache_write_test.py --channels 432 --only field --repeat 3

# 只验 1h 档时效性
python scripts\pindu_cache_write_test.py --channels 432 --ttls 1h --wait-1h 300
```

参数：`--channels` 渠道号列表（NewAPI pinned key 定点路由）、`--workers` 并发数（默认 24）、
`--repeat` 功能三每组合重复次数、`--only {all,mode,field}`、`--ttls {5m,1h}`、`--wait-1h` 等待秒数、`--out` 输出路径。

输出：`reports/_pindu_cache_write_<渠道号连写>.json`。

**并发模型（关键）**：两阶段全并发——阶段一把全部冷写请求一次性发出，阶段二按「自身冷写结束时刻 + 档位等待时长」
到点并发热读。总耗时 ≈ 单次请求 ×2 + 最长等待，与场景数无关。

### 2. `scripts/gen_pindu_cache_write_report.py`

```powershell
python scripts\gen_pindu_cache_write_report.py --src "reports\_pindu_cache_write_421_424_432.json"
python scripts\gen_pindu_cache_write_report.py --src "reports\_xxx.json" --tag 1h专项
```

参数：`--src` 测试脚本输出的 JSON、`--tag` 输出文件名附加标记。

输出（命名遵循 `reports/<渠道号>_<测试项>.html` 规范，多渠道时按渠道号连写）：

- `reports/pindu_<渠道号>_cache_write_test.html`（单渠道）
- `reports/pindu_<ID1>_<ID2>_<ID3>_cache_write_test.html`（多渠道横向对比总报告，仅在 ≥2 渠道时生成）

## 二、测试口径与踩坑记录

| 项 | 结论 |
| :--- | :--- |
| **Messages 协议的 mode 校验** | **只测正常请求 200 放行，不判非法枚举**。`prompt_cache_options` 是 OpenAI（GPT-5.6+ explicit cache breakpoints）的请求级字段，Anthropic Messages 规范里没有它（该协议用 `cache_control: {type:"ephemeral", ttl:"5m"\|"1h"}` 表达缓存）。跨协议网关对非本协议字段静默忽略是正确行为（LiteLLM 文档："For other providers, it will be ignored."），故 messages 返回 200 不计缺陷。见脚本 `MODE_SKIP` / `MODE_PROTO_OVERRIDE` |
| 缓存前缀长度 | 必须 ≥1024 token 才会建立缓存，长文本统一放 `system`（与缺陷单原始结构一致） |
| 前缀唯一性 | **必须每次随机**。固定长文会让「冷启动」直接命中历史缓存，冷/热对比完全失效（历史踩坑） |
| nonce 位置 | 必须**前置**在 system 最开头；追加在末尾时各场景共享同一段前缀，同样导致冷启动命中 |
| 冷/热一致性 | 同一场景内 cold 与 warm 必须使用完全相同的前缀，否则读不到刚写入的缓存 |
| **输出长度 `MAX_OUT`** | **按场景分档**：`MAX_OUT = 1`（默认，覆盖 Messages 非流式 / Responses 流式与非流式 / Chat 流式与非流式），`MAX_OUT_STREAM_MESSAGES = 32`（仅 Messages 流式）。取档由 `max_out_for(proto, stream)` 决定，分别落到 `max_tokens` / `max_output_tokens` / `max_completion_tokens`。<br>原因：Anthropic Messages 流式把 usage 拆在 `message_start` + `message_delta` 两个事件里，缓存写入量只挂 `message_delta`；`max_tokens=1` 时上游可能不再产生该事件，会把「写了缓存」测成「没写」。其余协议的 usage 是整 body 或独立汇总事件，与输出长度无关。<br>已知取值：1 会让 Messages 流式丢事件；32 / 128 / 4096 均可稳定上报（2~31 未做二分，严格最小值未知） |
| `include_usage` | 流式臂统一 `true`，保证 usage 能取到；`false` 时网关不返回 usage 块属 OpenAI 协议预期（`relay/compatible_handler.go:50-68` 的 `ShouldIncludeUsage`） |
| **功能三判定口径**（`judge_field` 六步） | ① 冷写非 200 → `blocked`（请求失败，缓存结论不成立）② **热读非 200 / 异常 → `error`**（网络抖动，不能说成「缓存未生效」，需复测）③ 两轮都无 usage → `bad` ④ 冷写>0 且热读=0 → `bad`（未命中）；冷写=0 且热读>0 → `bad`（写入量未上报）；两者皆 0 → `warn` ⑤ **1h 档等过 300s 仍读不到 → `bad`**（时效性硬项）⑥ **0 < 热读 < 冷写 → 降 `warn`**（部分命中，不算完整生效）。响应头/档位字段缺失只降 `warn`，不改判 `bad` |
| 脚本与报告判定是否一致 | 一致。`pindu_cache_write_test.py:judge_field` 与 `gen_pindu_cache_write_report.py:derive` 现采用同一套六步口径，报告侧额外补充档位归属与头值矛盾检查 |
| 渠道定点 | 用 NewAPI pinned key `sk-<base>-<渠道号>` 强制路由，不依赖权重随机 |
| 凭据 | 只从环境变量 / `HKCU\Environment` 读取（`NEWAPI_ADMIN_ACCESS_TOKEN`、`NEWAPI_ADMIN_KEY`），严禁硬编码 |
| 裸跑 | 必须无管道、无重定向裸跑 `python scripts\xxx.py`，否则 Windows 沙箱报 `Access to the path '\\.\pipe\LOCAL\dotnet_*' is denied` |

## 三、数据与产物

- 原始数据：`reports/_pindu_cache_write_*.json`（含每场景完整请求体、响应头、usage 原文、SSE 原文）
- 正式报告：`reports/pindu_<渠道号>_cache_write_test.html`、`reports/pindu_<IDs>_cache_write_test.html`

## 四、远端仓库（Forgejo）

本套件已作为独立仓库托管：`zhangyaowen/pindu-cache-write-suite`（私有，main 分支）
`https://git.mtest.andrue.asia/zhangyaowen/pindu-cache-write-suite`

| 远端路径 | 对应本地 |
| :--- | :--- |
| `pindu_cache_write_test.py` | `scripts/pindu_cache_write_test.py` |
| `gen_pindu_cache_write_report.py` | `scripts/gen_pindu_cache_write_report.py` |
| `site_creds.py` | `scripts/site_creds.py` |
| `selftest.py` / `tests/` | 新增：零出站自检 27 项 + 19 个 unittest |
| `baselines/ch369-kimi-k3-20261113/` | 新增：ch369 基线（`pindu_mode__` / `pindu_write__` 两臂） |
| `.forgejo/workflows/gate.yml` | 新增：baseline-lint → unittest → selftest → 脱敏扫描 → ocr-verdict |

与组织仓 `mtest/cache-hit-suite` 的关系：**不是一回事**，本仓测缓存**写入**侧（写入量是否上报、落在 5m/1h 哪个档位、
`Msh-Usage-Cache-Write-Tokens-*` 响应头），`cache-hit-suite` 测缓存**读取**侧（`cached_tokens`、净命中率、形态下限）。
一个渠道可以命中很好但从不告诉你写了多少，这类问题在只看 `cached_tokens` 的套件里看不出来。

本地改动同步到远端：

```powershell
Copy-Item scripts\pindu_cache_write_test.py .tmp_upload\ -Force
Copy-Item scripts\gen_pindu_cache_write_report.py .tmp_upload\ -Force
Copy-Item scripts\site_creds.py .tmp_upload\ -Force
pwsh -File .agents\skills\mtest-forgejo-collab\scripts\git_with_creds.ps1 -WorkDir .tmp_upload -Command "add -A"
```

（`git_with_creds.ps1` 的 `-Command` 按空格切分参数，提交请用 `git -c user.name=... commit -m "单行无空格消息"` 或先本地 `git commit` 再只把 `push` 交给它。）
