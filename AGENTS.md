# 工作区操作手册 (AGENTS.md)

> 本文件是主代理（lead）的唯一权威操作约定。CLAUDE.md 只做指针，不重复内容。

---

## 1. 这个工作区是干什么的

大模型 API 渠道准入验收与运营数据交付：

1. **协议兼容性探针** — OpenAI / Anthropic / Responses 三协议，30 例规范用例。
2. **长文本 / 长工具高并发压测** — 33k~300k 入参、TPM 打满、EOS 与首字耗时。
3. **NewAPI / 品度云日志审计** — 2.6 亿行日志表的精准窗口导出与费用对账。
4. **运营报表与办公交付** — Excel/Word/PPT 成品。

---

## 2. 目录约定（整理后）

| 路径 | 是什么 | 能不能动 |
| :--- | :--- | :--- |
| `compatibility_suite/` | 兼容性探针套件（含 `cases.json` 30 例） | 权威，勿改 |
| `replay_bench/` | 回放与压测引擎 | 权威，勿改 |
| `kimi_k3_suite/` | Kimi-k3 官方自测/功能/32k 压测三套件（`kimi-k3/` + `common/`） | 权威，勿改 |
| `scripts/` | 24 个已沉淀的参数化脚本 | 权威；加新脚本前先问用户 |
| `tools/` | 工作区治理工具（`ticket.py` 任务单、`workspace_reorg*.py`、`check_cordis_yaml.js`） | 治理层 |
| `presets/dsh-workspace-presets/` | 三个窄角色子代理预设（bundle 源） | 见第 5 节 |
| `_tasks/` | 任务单与回执（运行期工件，不入库） | 会被反复创建 |
| `reports/` | 报告归档；`reports/2026-10`、`reports/2026-11` 按月分桶 | 新报告进当月桶 |
| `docs/` | 稳定文档（Jenkins 改造、占位化手册、分层设计） | 权威 |
| `docs/pricing/` | 定价口径：4 个现行 xlsx + YL_* 7 个定价 .md + 官方刊例 csv | 权威，勿改 |
| `inputs/` | 已脱敏回放样本 4 个 | 权威 |
| `_attic/` | 整理时移入的历史文件（`MANIFEST.tsv` 有全部来源），**不入库** | 只读，别往里写新东西 |

**根目录纪律**：根目录只允许出现这 4 个必须留根的脚本 —— `pin_channel_suite.py`、`matrix_tier_runner.py`、`probe_327_three_protocols.py`、`probe_374_three_protocols_usage.py`（它们用 `Path(__file__).parent` 定位 `compatibility_suite/`、`inputs/`、`pin_targets.json`，挪走就断）。其余一律进 `scripts/` 或 `tools/`。**禁止在根目录新写一次性脚本** —— 用完的文件不进 `_attic` 就删，不留"临时验证"残骸。

---

## 3. 标准入口（只用这些，别自己造）

```powershell
# 解释器：一律用 python（D:\python\python.exe）。不要用 python3（WindowsApps 存根，会失败）。
# 办公库（openpyxl/pandas/python-docx/python-pptx/XlsxWriter）只有 bundled python 有：
#   C:/Users/28067/.dsh/dsh-runtimes/dsh-primary-runtime/dependencies/python/python.exe

# 1) 日志精准导出（必须带起止时间）
python scripts/fetch_newapi_logs.py --start "YYYY-MM-DD HH:MM:SS" --end "YYYY-MM-DD HH:MM:SS" [--token T] [--user U] [--output NAME]

# 2) 兼容性离线自检（无网络，改套件后必跑）
python compatibility_suite/api_compat_probe.py --self-test

# 3) 兼容性全量 30 例（会联网，需用户明确要求）
python compatibility_suite/api_compat_probe.py --url <GATEWAY> --key "$API_KEY" --model <MODEL>

# 4) 长工具 / 高并发回放
python replay_bench/kimi_k3_sep2_replay_bench.py inputs/issue1_error_case1.json --bust-cache --force-long-tool-args --concurrency 3 --repeat 10

# 5) 三协议抓包落盘
python probe_327_three_protocols.py --channel <ID>
python scripts/probe_three_protocols_by_channel.py --channel <ID> --model <MODEL>

# 6) Kimi-k3 三套件（cd kimi_k3_suite/kimi-k3；先 --dry-run 看计划，真跑必须加 --yes 且用户明确要求）
python test_functional.py --dry-run            # 指导文档功能自测（约 20~25 请求）
python test_kimi_k3_models.py --dry-run        # 完整功能检测（约 60 请求）
python test_kimi_k3_perf_32k.py --dry-run      # 32k 压测（360 会话，重负荷）
```

> **Tier 3 已停用**：`matrix_tier_runner.py` 的 Tier 3 依赖 `kimi-k3准入测试/pipeline_runner.py`，该源码已不在工作区（旧目录只剩 allure 静态产物，已归档到 `_attic/legacy-admission-allure/`）。现该层返回 `SKIPPED` 而非 ERROR。

> `check_thinking_blocks.py` **已不存在**（旧文档的死引用），思考块排查改用 `scripts/json_cn_*` 系列或 `scripts/replay_evidence_jsonl.py`。

---

## 4. 五条红线

1. **防全表扫描**：底层日志表 2.6 亿行。用户只说"抓日志"却没给起止时间 → 先问时间，**绝不裸查**。
2. **凭据**：走 `NEWAPI_ADMIN_ACCESS_TOKEN` / `NEWAPI_ADMIN_KEY`（环境变量，Windows 自动 fallback 注册表 `HKCU\Environment`）；`scripts/site_creds.py` 读 `.secrets/sites.env`。**任何 Key 不得出现在命令行、回复、报告里**。
3. **高危操作**：删文件/覆盖配置/强杀进程/外发未脱敏数据 → 先 `ask_user_question`。
4. **报告归档**：一律进 `reports/<YYYY-MM>/`，命名 `<渠道号>_<测试项>.html`（多渠道 `channel_<ID1>_<ID2>_<测试项>.html`）。不许"精简版/完美版/最终版/某某渠道"这类修饰词。**默认不出 HTML** —— 用户没要就不生成。
5. **最小化精确测试**：问什么测什么。禁止顺手追加基线组、复跑稳定性、多轮/缓存/长上下文、横向渠道、全量 30 例、并发压测、报告生成。要扩必须用户点头。

---

## 5. 子代理治理：任务单是唯一入口

问题背景：主代理下发任务后，子代理受上下文污染把"测 1 项"跑成"测 20 项"。

### 5.1 机制

- **任务单**（`tools/ticket.py`）把范围钉成文件。子代理只读这张单，不读整段对话。
- 单里有：角色、目标、逐条用例（脚本 + 参数）、脚本白名单、请求/时长上限、禁止项、`spec_sha256`。
- 子代理用 `ticket.py run <单号>` 执行，产出回执 `_tasks/<单号>.receipt.json`。
- 主代理用 `ticket.py verify <单号>` 核验：跑齐 / 没多跑 / 没跑白名单外脚本才算 `VERDICT=PASS`。
- 任务单被手改一个字段 → `run` 直接 exit 2 拒跑，并落 `blocked` 回执。

### 5.2 主代理派发流程（必须照做）

```powershell
# ① 写 spec（自己写，不交给子代理）
#    _tasks/spec.xxx.json：role / goal / deliverable / cases[] / limits / forbidden
python tools/ticket.py new --spec _tasks/spec.xxx.json      # → 拿到 T-xxxx
# ② 单号交给子代理（prompt 里只给单号 + 一句话，不给上下文）
# ③ 子代理回报后
python tools/ticket.py verify T-xxxx
python tools/ticket.py close T-xxxx
```

**派发 prompt 模板**（照抄，别扩写）：

```
你是【<角色>】子代理。任务单号：T-xxxxxxxx。
用 python tools/ticket.py show <单号> 读单，python tools/ticket.py run <单号> 执行。
只执行单子里列明的用例；单子之外的一个都不做。执行完按回执汇报。
```

不要把聊天历史、背景分析、上下游上下文塞进子代理 prompt —— 那正是扩项的来源。

### 5.3 三个窄角色（预设已安装并生效）

| 预设 id | 定位 | 有的工具 | 没有的（关键） |
| :--- | :--- | :--- | :--- |
| `test` | 测试执行 | pwsh / fs / jobs / todo / 专属技能 | **无 subagent、无 fork、无 workflow、无 ralph**、无 web、无 present |
| `query` | 数据查询 | 上述 + web | 同上 |
| `office-clerk` | 办公交付 | 上述 + web + present | 同上 |

三个预设**都不能再委派**（没有 `tool-subagent`），所以"子代理再叫子代理"> 这条扩项路径已被物理切断。主预设 `office` 的 `tool-subagent` 配置为 `allowedAgentPresets: [test, query, office-clerk]`、`maxDepth: 1`；`tool-subagent-fork` / `tool-workflow` / `tool-ralph` 已从 delegation 组移除。

### 5.4 改预设怎么做

bundle 源在 `presets/dsh-workspace-presets/`（`package.json` + `cordis.patch.yml` + `skills-test|query|office/`）。

```powershell
# 改完先校验 YAML（必须先剥 !!js，js-yaml 不认这个 tag）
node tools/check_cordis_yaml.js presets/dsh-workspace-presets/cordis.patch.yml
# 重新安装（profiles 里的 preset 行会按 insert 覆盖同名 id）
# plugin_manager action:install_bundle target:"D:\AI接入测试平台\presets\dsh-workspace-presets"
```

改主预设 `office` 则编辑 `C:\Users\28067\.dsh\profiles\desktop\cordis.patch.yml`，**改完必须重启 DSH 才生效**（旧目录 `$DSH_HOME/.agent-presets/<id>/` 已无人读取，勿再用）。

---

## 6. 沉淀知识

- **官方协议基准**：渠道 **166**（Moonshot 原厂 `api.moonshot.cn`）三协议 × 流式/非流式抓包，作为新渠道对齐基准。样本见 `reports/2026-11/channel_166_kimi-k3_three_protocols_raw.json`（对照 319）。知识库：`Kimi-k3-Official-Protocol-Standard.md`。
- **业务站点**：国内控制台 `http://www.pinducloud.com.cn/console/channel`｜国外 `https://pinducloud.cc/`｜超管 `http://124.220.201.99:8080/`｜杭州联通 `https://ai-hz.com.cn/`｜嘉兴电信 `http://115.228.159.110:18080/`｜视频站 `http://video.pinducloud.com.cn`。
- **定价表口径**：现行 4 个 xlsx 在 `docs/pricing/` —— `国内平台_17模型_分项排序定价表_留空折扣.xlsx`、`..._优化版.xlsx`、`国外站与video站_模型计价清单.xlsx`、`..._只读采集.xlsx`；YL_* 7 个定价 .md 与官方刊例 csv 也在同一目录。其余历史表格在 `_attic/xlsx/`。

---

## 7. 字段主动对齐（导出类任务）

用户说"导出输入输出"这类含糊字段时，默认补全：`请求ID`(首位) / `时间` / `用户` / `令牌` / `输入Token` / `输出Token` / `首字耗时(FRT)` / `otps` / `费用(Quota/$)` / `耗时` / `渠道链路`，并用 `present` 交付 Excel/CSV。
