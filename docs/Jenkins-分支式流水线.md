# Jenkins 分支式流水线（v3）

> 目的：把"一条直线跑完全部测试"改成**像应用一样的多分支图**——一个分组是一条分支，
> 分支下每个用例是一个节点，构建前勾选分组即可，构建中每个节点独立显示成功/失败与日志。

---

## 1. 形态

```
0-Plan 节点计划
      │
1-Nodes 分支执行
      ├── G01 对照组 · 3 节点 ──┬── control.json
      │                        ├── control.stream
      │                        └── control.badreq
      ├── G02 Token 基础 · 7 节点 ──┬── tokens.identical
      │                             ├── ...
      │                             └── tokens.stop
      ├── G05 工具调用 · 6 节点 ──┬── conf.tool_absent
      │                          └── ...
      ├── G09 离线自检 · 整组
      ├── G10 渠道定测 · 整组
      └── G11 全矩阵 · 整组
      │
2-Gate 汇总门禁    ← 读所有节点状态，算通过率，低于门禁线 FAILURE / 有失败但达标 UNSTABLE
      │
3-Report 归档      ← results/** 全归档，G10/G11 有 HTML 报告时挂侧边栏
```

- **每个节点 = 一个 stage**：`results/<分组>/<节点>.log` 是该节点独立日志，`results/status/<分组>__<节点>.txt` 是它的判定。
- 节点失败**不中断**兄弟节点（失败只记状态），汇总阶段统一裁决——这样才能一眼看出"哪几个点坏了、其余是否健康"。

## 2. 怎么选分组

| 参数 | 作用 |
| :--- | :--- |
| `G01` ~ `G11` | 勾选框，一个分组一条分支。默认只勾 `G01`（3 个节点，最省 Token） |
| `ALL_COMPAT` | 勾上则忽略 G01~G08 的勾选，8 组全跑（共 30 个节点） |
| `GROUPS_EXTRA` | 额外 id，逗号分隔（如 `G09,G10`），用于勾选框之外临时补跑 |
| `PARALLEL_CASES` | `true`=同组用例并行展开（放射状分支图）；`false`=组内串行（图上一条链） |
| `DRY_RUN` | 只打印动作、不发请求、**不绑凭据**——用来先看分支图长什么样 |

> 视图：构建页右上角 **Pipeline Graph / Pipeline Overview** 图标打开分支图；
> 图视图里有横向/纵向布局切换，选横向即是"从左到右"的效果。

## 3. 改分组（新增测试项 / 新增分组）

节点的定义有两处，必须同步：

1. `Jenkinsfile` 的 `parameters` 块：每个分组一条 `booleanParam`（Declarative 的参数块不能循环，只能静态写）；
2. `Jenkinsfile` 底部的 `groups()` 方法：同 id 的执行定义（`type` + `cases`）。

另有一份给人看/给外部脚本读的镜像：`ci/test_groups.json`。
`0-Plan` 阶段会做一致性体检，镜像里缺 id 时打印 `⚠️ ci/test_groups.json 缺少分组：...`。

**只加一个用例**（不动分组）：在 `groups()` 里对应分组的 `cases` 数组加一个 id，同时在 `ci/test_groups.json` 同步。

**加一个新分组**：
```groovy
// ① parameters
booleanParam(name: 'G12', defaultValue: false, description: '缓存写入 · N 节点')
// ② groups()
[id: 'G12', name: '缓存写入 · 2 节点', type: 'compat', cases: ['control.json', 'conf.usage_on']]
```

## 4. 节点类型（type）

| type | 跑什么 | 需要的参数 |
| :--- | :--- | :--- |
| `compat` | `compatibility_suite/api_compat_probe.py --case <id>`，一个用例一个节点 | `MODELS`（取第一个） |
| `self-test` | `matrix_tier_runner.py --self-test` | 无（离线） |
| `pin` | `pin_channel_suite.py -c <CHANNELS>` | `CHANNELS` + PAT + SK，缺 CHANNELS 记 `SKIP` |
| `matrix` | `matrix_tier_runner.py --channels ... --models ...` | `CHANNELS` + SK |

`SKIP` 不计入通过率分母（缺前置条件的分支不会拖低门禁）。

## 5. 判定

- 通过率 = `PASS / (节点数 - SKIP)`；
- 失败数 > 0 且通过率 < `MIN_PASS_RATE` → **FAILURE**；
- 失败数 > 0 但通过率达标 → **UNSTABLE**（有坏点但不阻断）；
- 全部通过 → **SUCCESS**。
- 节点未产出状态文件（`MISSING`，例如 Jenkins 中断）按**失败**计入。

## 6. 产物

```
results/
├─ plan.txt                  本次选了哪些分组/节点
├─ summary.md                节点结果表（控制台也打印）
├─ gate.txt                  PASS/FAIL/TOTAL/RATE/MIN
├─ status/G01__control.json.txt   每个节点的判定
├─ G01/control.json.log           每个节点的日志
├─ G01/control.json/              该节点的原始报文与报告
├─ G10/index.html            渠道定测报告（若有）
└─ G11/matrix_report.html    矩阵报告（若有）
```

## 渠道 + 用例拆分（PIN_SPLIT_CASES）

打开 `G10` + `PIN_SPLIT_CASES=true`，渠道定测不再是一个"整组节点"，而是**渠道 × 勾选的每个用例**各一个节点：

- 用例集来自你勾选的兼容分组（G01~G08）；一个都没勾时回退 G01 的 3 例。
- 每个节点执行：L0 预检（查渠道元数据、校验模型）→ L1 探活 → L2 该用例，跳过 L3 日志闭环。
- Key 是钉住渠道的 `sk-***-<渠道号>`，渠道号/模型不匹配会明确报 exit 2/4/5，不会静默通过。
- `MODELS` 留空时由 `pin_channel_suite.py` 从渠道元数据取首个模型。
- 门禁与预览通过 `nodesOf(g)` 统一口径统计，拆分后的每个节点都计入通过率。

对比：`G01~G08` 的节点打的是站点网关 + 注入 SK，**不绑定渠道**（测协议兼容性）；要"选渠道测兼容例"，用 `G10 + PIN_SPLIT_CASES`。

## 应用式入口：ai-test-platform-launch

Jenkins 上新增入口 Job **`ai-test-platform-launch`**（配置源：`ci/launcher-config.xml`），用 Active Choices（uno-choice 2.8.11）做成下拉式表单：

| 参数 | 控件 | 说明 |
| :--- | :--- | :--- |
| SITE | 下拉 | cn / global / video |
| CHANNELS | 输入框 | 渠道号，逗号分隔可多个 |
| MODELS | 级联下拉 | 换站点自动切换候选模型（脚本里的 map，改 XML 即可） |
| GROUPS | 多选 | 11 个测试分支，选几个跑几个 |
| PIN_SPLIT_CASES | 开关 | 渠道分支按用例拆成独立节点 |
| DRY_RUN | 开关 | 默认开，只校验不发请求 |

点 Build 后自动派发到 `ai-test-platform`，`build job: ..., wait: true`，下游结果即本 Job 结果。

注意：Active Choices 多选参数在 HTTP 提交时是**逗号拼接的单个值**（`GROUPS=G01 对照组,G10 渠道定测`），不要用重复同名参数，否则 500。入口脚本已兼容 List/String 两种形态。
