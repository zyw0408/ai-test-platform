# Jenkins 占位与凭据设计（v2 骨架）

> 适用：`Jenkinsfile`（Pipeline script from SCM）+ 本仓库脚本
> 目标：**密钥、PAT、模型名、渠道号、用例全部不写死**；本地能跑的命令，Jenkins 上原样能跑，反之亦然。

---

## 一、为什么不再往命令行传密钥

旧设计把 `--key "sk-..."` 直接拼进命令行，有两个泄漏面：

1. 进程命令行可被 `tasklist /v`、`ps aux`、`/proc/<pid>/cmdline` 读到；
2. Jenkins 控制台回显整条命令（掩码只在 `withCredentials` 绑定变量上生效，`--pat` 那种手填参数不受保护）。

**v2 规则：密钥只以环境变量形态注入，命令行里永不出现 `--key` / `--pat`。**
所有脚本本来就支持从环境变量取值，因此脚本源码零改动：

| 脚本 | 读的变量 | 说明 |
| :--- | :--- | :--- |
| `pin_channel_suite.py` | `NEWAPI_ADMIN_ACCESS_TOKEN`（PAT）、`NEWAPI_ADMIN_KEY`（管理员 SK） | `get_pat()` / `get_admin_key()` 内部按序回退 |
| `compatibility_suite/api_compat_probe.py` | `API_COMPAT_KEY` | `--key` 缺省时读取 |
| `matrix_tier_runner.py` | `K3_KEY` | 文件优先（`测试参数和key.env`/`.env`），文件缺失才回退该变量 |

---

## 二、占位契约（参数 → 环境变量 → 脚本）

Jenkins 构建参数只做三件事：**选模式、选站点、给三个业务值（渠道号/模型名/用例）**，其余全部由占位层翻译成环境变量。

| 构建参数 | 翻译成的环境变量 | 谁消费 | 留空的行为 |
| :--- | :--- | :--- | :--- |
| `CHANNELS` | `TARGET_CHANNEL_ID` | `pin_channel_suite.py` | 渠道模式下直接报 exit 10 |
| `MODELS` | `MODEL_NAME` / `MODELS` | 两个 runner | **留空 = 由脚本查渠道元数据自动取首个模型**（预填充模型的核心机制） |
| `TEST_CASES` | `TEST_CASES` | `pin_channel_suite.py` | 留空 = 跑全部 30 例 |
| `STRATEGY` | `STRATEGY` / `--strategy` | pin / matrix | smoke=预检+探活；compat=兼容回归；full=全量含日志闭环 |
| `BASE_URL` | `GATEWAY_URL`、`PINDU_CN_BASE_URL` | 全部 | 留空 = 按 `SITE` 取默认站点 |
| `MIN_PASS_RATE` | `MIN_PASS_RATE` | pin / matrix | 默认 90.0 |
| `TIMEOUT_SEC` | `TEST_TIMEOUT` | 全部 | 默认 180 |
| `MODEL_MATCH` | `MODEL_MATCH` | `pin_channel_suite.py` | exact / normalized / fuzzy …，模型名写法有偏差时用 |

### 站点默认地址

| SITE | BASE_URL 默认值 |
| :--- | :--- |
| `cn` | `https://pinducloud.com.cn` |
| `global` | `https://pinducloud.cc` |
| `video` | `http://video.pinducloud.com.cn` |

### 密钥的三种形态（KEY_MODE / PAT_MODE）

| 值 | 含义 | 适用场景 |
| :--- | :--- | :--- |
| `credential` | 从 Jenkins 凭据库取（`withCredentials` 注入，控制台自动打码） | **线上/团队日常**，推荐 |
| `file` | 从 `ENV_FILE_PATH`（默认 `${WORKSPACE}/测试参数和key.env`）读第一个 `sk-` | 本地 agent 上已有 env 文件，不想把 Key 存进 Jenkins |
| `none` | 不注入，交给 agent 自身的用户环境变量 / 脚本文件回退 | 机器上已配好 `NEWAPI_ADMIN_KEY` 等；或本就有 PAT 缺失的情况 |

**PAT 与 KEY 分开设**，因为两者经常不同源：PAT 是管理接口凭证（查渠道元数据、查日志），SK 是推理凭证（拼 `sk-***-<渠道号>` 钉渠道）。

---

## 三、四种运行模式（RUN_MODE）

| RUN_MODE | 做什么 | 需要 PAT | 需要 SK | 脚本 |
| :--- | :--- | :--- | :--- | :--- |
| `self-test` | 离线自测，不联网、不消耗 Token | ✗ | ✗ | `matrix_tier_runner.py --self-test` |
| `pin-channel` | **定渠道测试**：L0 预检 → L1 探活 → L2 兼容 → L3 日志闭环 | ✓ | ✓ | `pin_channel_suite.py` |
| `raw-key` | **无 PAT 降级路径**：裸 Key 直连网关跑兼容性用例 | ✗ | ✓ | `api_compat_probe.py` |
| `matrix` | 多渠道 × 多模型耗时分级矩阵 | 视渠道而定 | ✓ | `matrix_tier_runner.py` |

### 没有 PAT 时怎么办

`pin-channel` 的两层依赖是解耦的：

- L0 预检、L3 日志闭环 → 走管理 API，**必须有 PAT**；
- L1 探活、L2 兼容 → 只用 SK 拼出的 `sk-***-<渠道号>` 打推理接口，**不需要 PAT**。

所以 `PAT_MODE=none` 时不要硬跑 `pin-channel`，改选 **`raw-key`**：把同一个令牌（能钉渠道就带后缀 `sk-xxx-391`，不能钉就是普通 `sk-xxx`）+ 模型名 + 网关地址交给探针，照样出 30 例兼容性结论，只是拿不到「日志里渠道号是否命中」这一层证据。

判定口径要跟着变，不能混：

| 模式 | 能得出的结论 | 不能得出的结论 |
| :--- | :--- | :--- |
| `pin-channel` | 该渠道确实被请求命中，且协议兼容 | — |
| `raw-key` | 该令牌/网关/模型组合协议兼容 | 不能证明请求落到了哪个渠道 |

---

## 四、退出码（门禁依据）

| 码 | 含义 | 典型原因 |
| :--- | :--- | :--- |
| 0 | 通过 | — |
| 2 | 前置条件失败 | 缺 PAT/SK、鉴权错、渠道不存在 |
| 4 | 渠道被禁用 | 后台 status≠1 |
| 5 | 渠道号与模型名对不上 | 用 `MODEL_MATCH=normalized/fuzzy` 或改模型名 |
| 6 | 定渠道探活失败 | 上游不可用 |
| 7 | 兼容通过率未达门禁 | 看报告 failures |
| 10 | 未给渠道号/目标名 | 补 `CHANNELS` |

---

## 五、产物落点

| 模式 | 目录 |
| :--- | :--- |
| `self-test` / `matrix` | `results/matrix_results/`（`matrix_summary.json|.md|.html`） |
| `pin-channel` | `results/pin/`（`<渠道号>_定渠道测试.html|.json|.md`） |
| `raw-key` | `results/compat/`（`report.json` + 逐例明细） |

Jenkins 侧边栏 HTML 报告读 `results/pin`（存在才发布），归档 `results/**`。

---

## 六、待补齐（骨架外）

- `scripts/pindu_cache_write_test.py` 等缓存类脚本尚未重新入库，`RUN_MODE=cache-write` 暂未开放；
- `pin_targets.json` 目标注册表已入库，可用 `TARGET_NAME` 免填渠道号/模型名（下一版加该参数）。
