# 去重回归矩阵 · Jenkins 接入（G13）

> 把 481 项测试项台账洗成 416 项干净集合，用一条独立流水线分支跑，报告按 119 项验收同款样式渲染。
> 落地时间 2026-12-09；数据源 `ci/item_matrix.json`，执行器 `ci/run_item_matrix.py`，渲染器复用 `ci/render_vendor119_html.py`。

## 1. 为什么要洗一遍

台账 481 项里 **53 个重复组、118 项互相同名同义**（同一件事在 2~7 个脚本里各写了一遍），
真正跑回归时会被重复计费、重复判失败。清洗后 **416 项**，每组只留一份，被合并的 65 项写进
`item_matrix.json` 的 `dropped[]`，保留「谁被谁吸收」的追溯链。

选代表的口径（`ci/build_item_matrix.py::pick`）：

1. **能单跑优先**：能按用例号单独执行的脚本 > 只能整脚本跑的 > 只剩历史证据的静态矩阵；
2. 同为可单跑时，留**名字更长**（信息更全）的那条；
3. 仍并列按脚本路径字典序，保证可重复。

## 2. 清洗结果

| 官方维度 | 原始 481 | 去重后 416 |
| :--- | ---: | ---: |
| 模型能力 | 258 | 211 |
| 接口协议 | 80 | 73 |
| 工具调用 | 77 | 68 |
| 性能与容量 | 15 | 14 |
| 核心工作流 | 4 | 4 |
| 调试运维 | 2 | 2 |
| 未归类 | 45 | 44 |
| 生态集成 | 0 | 0 |

执行粒度（决定 Jenkins 里怎么跑）：

| 粒度 | 项数 | 含义 | 涉及脚本 |
| :--- | ---: | :--- | :--- |
| `case` | 220 | 一个测试项一条命令，可单独看红绿 | `api_compat_probe.py --case`、`admission_vendor119_runner.py --only`、`probe_455_thinking_absent.py --cond`、`yujian_cache_test.py --case`、`kimi_k31_pro_chat_cache_acceptance.py --cases`、`probe_kimi_k31_pro_feedback.py --items` |
| `script` | 164 | 脚本内部是矩阵，整脚本跑一次，项继承同一结论 | kimi 两套套件、`pindu_cache_write_test.py`、`cache_ttl_tier_verify.py`、36 项矩阵、各类单点探针 |
| `evidence` | 32 | 只剩历史报告，没有执行器，跑不了 | `admission_cases_vendor_report36.json`、`vendor_retest/cases_vendor_retest.json` |

可执行单元共 **304 个**（case 220 + script 84），覆盖 384 项；32 项 evidence 默认记 SKIP。

## 3. 三条跑法

```powershell
# ① 离线自检（不发请求、不要凭据）：查矩阵完整性、执行脚本是否都在、参数模板是否都展开
python ci/run_item_matrix.py --self-test

# ② 看计划 + 出灰色 HTML（GATED），不花一分钱
python ci/run_item_matrix.py --dim A9 --limit 5 --dry-run

# ③ 真跑某个能力面
python ci/run_item_matrix.py --dim A9 --url https://pinducloud.com.cn/v1 --model kimi-k3.1-pro --channel 421
```

常用滤器：`--dim A9,A1`（官方子能力）、`--branch 模型能力`（官方维度）、`--kind case|script`、
`--ids control.json,C-097`、`--limit N`（单元数上限）、`--include-evidence`。

退出码：全 PASS → 0；有 FAIL/ERROR → 1（供 Jenkins 门禁直接吃）。

## 4. Jenkins 里的形状

`Jenkinsfile` 新增一条分支 **G13 去重回归矩阵 · 整组**，与 G01~G12 并列，勾选即跑：

| 参数 | 默认 | 说明 |
| :--- | :--- | :--- |
| `G13` | false | 勾上即执行本分支 |
| `ITEM_DIM` | `A9` | 跑哪些官方子能力，逗号分隔；**留空=全部 416 项** |
| `ITEM_KIND` | `all` | `case` 只跑 220 个可单跑项 / `script` 只跑整脚本 / `all` 两档都跑 |
| `ITEM_LIMIT` | `0` | 最多跑多少个执行单元（0=不限），小批量验证链路时填 5 |
| `DRY_RUN` | false | 只列计划、发 GATED 灰标，不请求 |

- 产物：`results/G13/item_matrix.json`（回执）+ `item_matrix.html` + `item_matrix.css`
- 归档：`archiveArtifacts results/**`；报告页在构建页侧栏 **去重回归矩阵**（`publishHTML`）
- 门禁：沿用 `MIN_PASS_RATE`（默认 90%），`results/status/G13__items.txt` 参与 2-Gate 统计

## 5. 渲染口径 = 119 项验收同款

不另写样式，直接复用 `ci/render_vendor119_html.py`：

- 回执 JSON 与 119 项验收**完全同构**（`meta` / `counts` / `cases[{id,tier,verdict,asserts,note,latency_s}]`）；
- 渲染器只加了一个 `--heading` 参数（默认仍是「119 项第三方接口验收」，G13 传「去重回归矩阵」），旧调用行为不变；
- 配色沿用：PASS 绿 / FAIL 红 / REC 蓝 / GATED 灰 / SKIP 浅灰 / ERROR 橙；卡片 + 表格 + 断言逐条展开；
- **样式写外部 `.css`，不内联** —— Jenkins 归档页 CSP 是 `style-src 'self'`，内联 `<style>` 会被掐成无样式纯文本。

## 6. 维护动作

| 场景 | 改哪里 |
| :--- | :--- |
| 改了分类规则 / 新增测试脚本 | 重跑 `temp/_classify_items.py` → `ci/build_item_matrix.py`，`ci/item_matrix.json` 与 `reports/2026-12/测试项台账_去重版.xlsx` 一起刷新 |
| 新脚本支持了用例级开关 | 在 `ci/build_item_matrix.py::EXECUTORS` 里把它从 `script` 提成 `case`，补 `argv` 模板与 `env` 名 |
| 新脚本换了参数名 | 同步改 `ci/run_item_matrix.py::BASE_FLAGS` 与 `KEY_ENV`（照抄脚本 argparse，别凭印象加） |
| 报告样式要变 | 只改 `ci/render_vendor119_html.py`，G13 与 119 项验收同时生效（一份样式，两处复用） |

## 7. 已知边界

- `probe_455_thinking_absent.py` 的网关写死在脚本里（`GATEWAY` 常量），`--url` 对它无效，只能改脚本；
- `evidence` 32 项（vendor_report36 / vendor_retest）没有任何 runner，是历史证据，不要指望它们在 CI 里变绿；
- `script` 粒度的 164 项：脚本里任一子项失败，整脚本 FAIL，该脚本名下所有项一起红——看 `note` 里的脚注定位具体子项。
