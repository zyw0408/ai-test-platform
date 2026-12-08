# 119 项验收接入 Jenkins

把 `115_Kimi_K3_第三方接口测试验收报告.pdf` 与 `115_Kimi_K31_Pro_第三方接口测试验收报告.pdf`
里的 **119 项**用例做成可重复执行的流水线，不再靠人肉按报告点。

## 1. 涉及文件

| 文件 | 作用 |
| :--- | :--- |
| `scripts/admission_cases_vendor119.json` | 两份报告机械抽取的用例目录（编号 / 标题 / 分组 / 报告判定 / 验收标准原文），**不手工编辑** |
| `scripts/admission_vendor119_runner.py` | 执行器：119 条实现 + 断言引擎 + 判定与回执 |
| `ci/Jenkinsfile.vendor119` | 本流水线（独立 Job 用，不动主线 `Jenkinsfile` 的 G01~G12） |
| `docs/119项验收-Jenkins接入.md` | 本文 |

用例分级（由目录里的 `disposition` 决定，任何脚本都不许改）：

- `exec` 97 项 —— 默认就跑。
- `heavy` 15 项 —— 长上下文 / 缓存 / 性能采样，**有真实费用**，必须 `INCLUDE_HEAVY=true`。
- `wait` 4 项 —— 长等待（单条最长 420s），必须 `ALLOW_WAIT=true`。
- `skip` 3 项 —— 报告口径记「不适用」（文件 ID 引用 / 删除文件合同项），本地不可判，永远 SKIP。

## 2. 三种跑法

| 场景 | 参数 | 说明 |
| :--- | :--- | :--- |
| 验收判定 | `BASELINE=false` | 按报告"验收标准"逐项判 PASS/FAIL，过门禁线才 SUCCESS |
| 官方基线 | `BASELINE=true` | 渠道 166 / 354 原厂，只录观测快照、不下结论（`overall=BASELINE`） |
| 看计划 | `DRY_RUN=true` | 不发请求、不需要凭据 |

判定口径：`REC` 只记证据（响应码 / 字段 / 数值），`GATED` 是被成本闸门拦住，两者都不计入通过率分母。

## 3. 本地跑（与 Jenkins 同一套参数）

```powershell
# 离线自检：目录完整性 + 断言引擎单测，不联网
python scripts/admission_vendor119_runner.py --self-test
python scripts/admission_vendor119_runner.py --unit-test

# 验收判定（经网关、渠道 115、K3.1 Pro）
python scripts/admission_vendor119_runner.py `
  --base-url https://www.pinducloud.com.cn --channel 115 --via-gateway `
  --model kimi-k3.1-pro --group P,C,M,R --summary `
  --out reports/2026-12/115_kimi-k31-pro_119.json

# 官方基线（只录观测；166=K3 原厂、354=K3.1 Pro 原厂）
python scripts/admission_vendor119_runner.py `
  --base-url https://www.pinducloud.com.cn --channel 166 --via-gateway `
  --model kimi-k3 --group P,C,M,R --record-baseline --summary `
  --out reports/2026-12/166_official_baseline.json
```

> ⚠️ 站点地址必须带 `https`。`http://www.pinducloud.com.cn` 对 POST 会返回
> `404 {"error":{"message":"Invalid URL (GET /v1/chat/completions)"}}`，看着像接口不存在，其实是网关判的。

## 4. Jenkins 里怎么建

Job 类型 **Pipeline script from SCM**（与主线同仓库）：

- Repository：`https://github.com/zyw0408/ai-test-platform.git`
- Branch：`*/main`
- Script Path：`ci/Jenkinsfile.vendor119`
- 建议 Job 名：`vendor119-admission`

首次建 Job 后先跑一次 **`DRY_RUN=true`**：不碰凭据、不发请求，确认参数与路径都通。

### 参数速查

| 参数 | 默认 | 说明 |
| :--- | :--- | :--- |
| `CHANNEL` | 115 | 渠道号；`VIA_GATEWAY=true` 时管理员 Key 自动拼 `-<渠道号>` 钉住 |
| `MODEL` | kimi-k3 | `kimi-k3` / `kimi-k3.1-pro` |
| `SITE` / `BASE_URL` | cn / 空 | cn=`https://www.pinducloud.com.cn`；`BASE_URL` 非空时优先 |
| `GROUPS` | P,C,M,R | P=协议面 C=能力面 M=多轮 R=Responses |
| `INCLUDE_HEAVY` / `ALLOW_WAIT` | false | heavy 与 wait 闸门 |
| `BASELINE` | false | 只录观测 |
| `MIN_PASS_RATE` | 100 | 已判定项通过率门禁 |
| `VIA_GATEWAY` | true | 关掉=直连厂商 Key（`VENDOR115_KEY` / `JX_KEY`） |
| `KEY_MODE` / `CRED_ID_KEY` | credential / `newapi-admin-key` | 凭据来源；`file` 时从 `ENV_FILE_PATH` 抓 `sk-` |
| `PAT_MODE` / `CRED_ID_PAT` | credential / `newapi-pat` | PAT 来源 |
| `OUT_DIR` | results | 回执 JSON 与服务端日志归档目录 |
| `BASELINE_REF` | 空=按 `MODEL` 自动选 | `kimi-k3`→`166_official_baseline.json`，`kimi-k3.1-pro`→`354_official_baseline.json`；写 `none` 关掉比对 |
| `BASELINE_GATE` / `BASELINE_MAX_DIFF` | off / 0 | 偏差是否影响档位；`hard` 超阈值判 FAILURE |
| `RENDER_ONLY` | false | 只渲染 4 份页面，不跑用例（改样式或并完基线后用，秒级、零费用） |
| `CONCURRENCY` | 6 | 用例级并发；缓存链 C-097/098/099/104 与工具链 C-073/076/077/078/080 自动绑成串行单元 |
| `TIMEOUT_SEC` / `PERF_SAMPLES` | 180 / 5 | 单请求超时秒数 / 性能采样次数（仅 heavy） |
| `RESUME` | false | 断点续跑：沿用已有回执判定，只重跑 BLOCK/ERROR/GATED |
| `DRY_RUN` | false | 只打印动作不发请求（无需凭据） |

密钥口径与主线一致：**永不进命令行**，只以环境变量注入（`NEWAPI_ADMIN_KEY` / `VENDOR115_KEY` /
`JX_KEY` / `PINDU_CN_TOKEN`），控制台自动打码。

## 5. 阶段与产物

| 阶段 | 做什么 |
| :--- | :--- |
| `0-Plan 计划` | 清 `results/`、打印渠道/型号/站点/分组/闸门 |
| `1-SelfTest 离线自检` | `--self-test` + `--unit-test`，任一失败直接中断（先证明执行器没坏） |
| `2-Run 119 项执行` | 跑用例，回执写 `results/vendor119_ch<渠道>_<型号>.json` |
| `3-Gate 判定` | 读回执算通过率，按 `MIN_PASS_RATE` 定档；基线模式恒 SUCCESS |

产物：回执 JSON（含每项的 `asserts`、`observe` 快照、`report_verdict`、与报告的 `report_agreement` 对照）
+ `results/exit_code.txt`（执行器原始退出码，0 正常 / 2 网络不可达 / 3 有未达标项）。

## 6. 官方基线怎么用

基线是"原厂口径"，用来回答"这条期望在官方那边成立吗"：

- 基线跑完看 `report_agreement`：`agree` / `mismatch`。mismatch 就是**报告期望与原厂行为不一致**的项。
- 166（K3）首次基线实测：96 项录得证据、19 GATED、4 SKIP、99 次请求；
  与报告判定一致 86 项，不一致 4 项 —— `C-001`（删 `model` 字段官方仍 200，报告期望 400）、
  `C-046` / `C-047`（本次达标、报告未达标）、`C-049`（要求原样输出 `A|CUT|B`，官方 content 为空、reasoning 吃掉预算）。
- 结论：报告里一批状态码期望是**原厂直连口径**，经 NewAPI 网关跑天然对不齐；判定这类项必须拿基线对照，
  不能拿网关结果直接判渠道不合格。
- 354（K3.1 Pro）基线：`REC 96 / GATED 19 / SKIP 4`，99 次请求，与报告一致 83 项、不一致 7 项。
  其中 `C-060` 是 429 限流打挂（单项重测 200，与报告一致），实际行为差异 6 项：
  - `C-001` 删 `model` 字段官方仍 200（网关补 model），报告期望 400 —— 与 166 表现一致
  - `C-046` / `C-047` 前缀续写本次正常（`DE` / `6, 7, 8, 9, 10`），报告当时判未达标
  - `C-075` / `C-086` / `C-087` 参数校验返回 400（符合期望），报告当时判未达标
  → 结论：354 上"报告未达标、本次达标"这 5 项属于官方已修复/当时环境问题，不是当前缺陷。
- 基线跑完看 `report_agreement` 里的 `mismatch`，**但先排除 429**：限流会让整条用例判成未达标，
  表现为 `status 期望 200 实得 429`，用 `--only <编号>` 单跑一条即可确认（354 的 C-060 就是这样）。
  两次基线都出现过 429（166：0 次；354 首轮：C-050/C-070 连续、次轮 C-020/C-060 各 1 次），
  长跑建议在低峰期或换独立 Key。

### 6.1 双层判定：契约判达标，基线标偏差（默认口径）

- **契约断言**（报告验收标准）决定 `PASS / FAIL` —— 这是"渠道合不合格"的唯一依据。
- **官方基线**只做行为指纹比对，逐项标 `SAME / DIFF / NA`，回执里落 `baseline_ref{same,diff,na,diff_ids}`。
- 为什么不让基线当达标线：354 基线固化了原厂当时的毛病（`C-046` 前缀续写返回空、`C-047` 没续写、
  `C-075`/`C-086`/`C-087` 参数校验未生效）。若"与基线一致才达标"，正常渠道反被判不一致。
- 参数：`--baseline-ref <json>`、`--baseline-gate off|soft|hard`（默认 `off`）、`--baseline-max-diff N`（默认 0）。
  `soft` 超阈值 → 退出码 4（Jenkins 记 UNSTABLE）；`hard` 超阈值 → `overall=FAIL` 且退出码 1。
- 指纹只比稳定行为：`status`、`finish`、工具名集合、内容长度分档（`0 / 1-30 / 31-300 / >300`）、
  是否收到 `[DONE]`、各断言真假。`record / status / finish / n_choices / cache_* / ttl_* / ttft/* / tpot/*`
  这类"只看不判"的 op 不参与比对，免得噪声盖住真差异。
- 易抖项显式豁免：`BASE_UNSTABLE["354_official_baseline"] = {C-046, C-047, C-075, C-086, C-087}`
  （官方已修复或当时环境问题），标 `NA` 而不是 `DIFF`。
- Jenkins 侧对应参数 `BASELINE_REF` / `BASELINE_GATE` / `BASELINE_MAX_DIFF`，判定阶段会把
  「一致 / 偏差 / 不比对」三数打进构建日志。

### 6.2 断言以官方实测为准（2026-12 起）

两个官方模型各自采一份基线，把"官方到底怎么回"当成断言的唯一依据：

| 基线文件 | 模型 | 采集方式 |
| :--- | :--- | :--- |
| `reports/2026-12/166_official_baseline.json` | kimi-k3 | `--via-gateway --channel 166 --record-baseline --include-heavy --allow-wait` |
| `reports/2026-12/354_official_baseline.json` | kimi-k3.1-pro | `--via-gateway --channel 354 --record-baseline --group P,C,M,R` |

按官方实测改过的断言（原来照报告抄，官方并不这么回）：

- `C-001` 删 `model` 字段：官方返回 **200**（网关补 model），期望从 400 改成 200。
- `C-004` 不存在的模型：官方返回 **400**（不是报告写的 404），期望改 400 并校验 error 对象。
- `C-048` partial + 严格 schema：官方可能直接回整段 JSON 而不是续写片段，判分改为"拼接或整段能过 schema"即达标。
- 所有请求遇 **429** 自动退避重试（`Retry-After` 或 8s/16s，最多 3 次），限流不再污染基线。

两条踩过的坑，别再踩：

1. **网关必须 https**。`http://www.pinducloud.com.cn` 对 `/v1/chat/completions` 一律 404
   （`{"message": "Invalid URL (GET /v1/chat/completions)"}`），用 http 采出来的基线整轮 404、全部报废 —— 166 首版基线就是这么废的。
2. `PINDU_GATEWAY` 环境变量优先于默认值；Jenkins agent 上没设就必须靠 runner 默认的 https。

### 6.3 并发与断点续跑

长跑（含 heavy / TTL 等待）中途掉线不再从头再来：

- `--concurrency N`（Jenkins 参数 `CONCURRENCY`，默认 6）：用例级并发。共用 `ctx.memo` 的用例自动绑成同一串行单元
  —— 缓存链 `C-097/098/099/104`、工具链 `C-073/076/077/078/080`；每个单元独占 `Client` 与 `Ctx`，
  `requests.Session` 不跨线程共享。实测 354 全量从 543s 降到 387s（网络抖动另计）。
- `--resume`（Jenkins 参数 `RESUME`）：若 `--out` 已有回执，`PASS/FAIL/REC/SKIP` 一律沿用，只重跑
  `BLOCK/ERROR/GATED`，跑完按目录顺序合并回同一份回执，`meta.requests` 累加。回执读不回来就整轮重跑。
- 429 / 连接重置 / 读超时都在 `Client._open()` 里退避重试（6/12/24s，429 优先遵 `Retry-After`），
  并发打满时单元级还会再等 15s/30s 重测一次，避免把限流写进基线。


`vendor119-admission` 的 agent 是 **Debian 13 (trixie) 容器**，`PATH` 只有
`/opt/java/openjdk/bin:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin`，
**里面没有任何 python**（`python3` / `python` / `python3.x` 全部 not found，也没有 docker）。
主线 `ai-test-platform` 的 build #19~#23 全是 `DRY_RUN=true`、只 echo 不执行，所以这个问题一直没暴露。

流水线的处理方式（`BOOTSTRAP_PY=true`，默认开）：

1. `resolvePy()` 先按 `PYTHON_PATH` → PATH 探测（8 个候选名）找解释器；
2. 都找不到就用 **uv**（静态单文件二进制，无需 root）装到 `$HOME/.local`，再 `uv python install 3.11`；
3. 最终解释器是 `$HOME/.local/bin/uv run --python 3.11 --with requests python` —— 执行器唯一的
   第三方依赖是 `requests`，用 `--with` 现场装进独立环境（uv 有缓存，第二次起 2ms 命中）。

装好之后留在 `$HOME/.local`，后续构建直接复用；要彻底可靠，建议让管理员在 agent 镜像里预装
`python3 + requests`，然后把这个 Job 的 `PYTHON_PATH` 指过去、关掉 `BOOTSTRAP_PY`。

**真实跑之前还需要一个 Jenkins 凭据**：`KEY_MODE=credential`（默认）要求系统级 Secret text
凭据 `newapi-admin-key`（值为 `sk-` 开头的模型调用 Key），`PAT_MODE=credential` 要求 `newapi-pat`。
这两个凭据目前在 Jenkins 上**不存在**（404），所以只能先跑 `DRY_RUN`；要真跑，二选一：
建这两个凭据，或用 `KEY_MODE=file` + `ENV_FILE_PATH` 指向工作区里的 env 文件。

## 7. 执行器环境（Jenkins agent 无 python）

endor119-admission 的 agent 是 **Debian 13 (trixie) 容器**，PATH 里没有任何 python；流水线 BOOTSTRAP_PY=true 时用 uv 现场装一个到 $HOME/.local，见下方历史记录。

## 8. 报告命名与产物（金总测试脚本）

对外统一叫 **金总测试脚本**，内部文件名保持不变（流水线按路径引用，改名会断）：

| 对象 | 显示名 | 回执 / 页面 |
| :--- | :--- | :--- |
| 166 官方基线 | 金总测试脚本 · kimi-k3 官方接口实测记录 | `reports/2026-12/166_official_baseline.{json,html}` |
| 354 官方基线 | 金总测试脚本 · kimi-k3.1-pro 官方接口实测记录 | `reports/2026-12/354_official_baseline.{json,html}` |
| 115 第三方（K3.1 Pro） | 金总测试脚本 · kimi-k3.1-pro 第三方接口（渠道 115） | `reports/2026-12/jinzong_115_kimi-k3.1-pro.{json,html}` |
| 115 第三方（K3） | 金总测试脚本 · kimi-k3 第三方接口（渠道 115） | `reports/2026-12/jinzong_115_kimi-k3.{json,html}` |

HTML 不入库，由 `ci/build_official_report.py` 在构建时现渲染（`4-Publish 报告` 阶段），
样式走外部 `.css` —— Jenkins 归档视图的 CSP 是 `style-src 'self'`，内联 style 和脚本都会被掐。

渠道 115 的第三方接口直连（不走品度网关，因为网关侧 `-115` 钉住目前返回 404）：

```powershell
$cfg = @{}; Get-Content .secrets\sankoutian.env | ForEach-Object { $l=$_.Trim(); if($l -and -not $l.StartsWith('#') -and $l.Contains('=')){ $i=$l.IndexOf('='); $cfg[$l.Substring(0,$i)]=$l.Substring($i+1) } }
$env:SANKOUTIAN_TOKEN = $cfg['SANKOUTIAN_TOKEN']
python scripts/admission_vendor119_runner.py --model kimi-k3.1-pro `
  --base-url $cfg['SANKOUTIAN_BASE_URL'] --key-env SANKOUTIAN_TOKEN `
  --baseline-ref reports/2026-12/354_official_baseline.json `
  --summary --out reports/2026-12/jinzong_115_kimi-k3.1-pro.json
```

### 8.1 报告版式（对齐《模型准出测试报告》）

页面结构固定为五段，与星冕那套准出报告一致：

1. 顶部渐变 header：标题 + 芯片（端点 / 模型 / 判定口径 / 比对基线 / 报告时间 / 用例清单 / 请求次数 / 耗时）
2. 六张指标卡：用例总数 / 通过 / 未通过 / 跳过·未实测 / 通过率 / 与官方基线偏差
3. 模块统计：按 P / C / M / R 四组画三段进度条（绿通过·红未通过·黄跳过）+ 分组合计
4. 未通过用例速览：编号 + 标题 + 是否基线不一致，点号跳转
5. 左树右详情：左侧静态用例树（锚点跳转，不依赖 JS），右侧每条用例一张卡 ——
   `断言判断`（✓/✗ + 期望/实得）、`请求数据 / 响应数据`（左请求右响应 + 真实报文）、
   `官方基线对照`（一致绿条 / 不一致差异表「字段 | 官方基线 | 本次实测」/ 不比对原因）

生成：`python ci/build_official_report.py <回执.json> -o <页面.html> --title "<标题>"`，
同目录产出同名 `.css`。


