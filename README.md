# AI 接入测试与日志分析平台

大模型 API 渠道准入验收、协议兼容性探针、长工具高并发压测、NewAPI 日志审计与运营报表交付。

> **所有操作约定以 [AGENTS.md](AGENTS.md) 为准**，本文件只做导航。

---

## 目录导航

```
D:\AI接入测试平台
├─ AGENTS.md                  # 唯一权威操作手册（目录约定/标准入口/红线/子代理治理）
├─ CLAUDE.md                  # 指针，指向 AGENTS.md
├─ compatibility_suite/       # OpenAI/Anthropic 三协议兼容性探针（30 例 + cases.json）
├─ replay_bench/              # 长工具 / 高并发回放压测引擎
├─ kimi_k3_suite/             # Kimi-k3 官方三套件（功能自测 / 完整检测 / 32k 压测）
├─ scripts/                   # 24 个参数化运维与抓包脚本
├─ tools/                     # 治理工具：ticket.py 任务单、workspace_reorg、check_cordis_yaml
├─ presets/dsh-workspace-presets/   # 三个窄角色子代理预设（test / query / office-clerk）
├─ _tasks/                    # 任务单与回执（运行期工件，不入库）
├─ reports/                   # 报告归档，按 2026-10 / 2026-11 分桶
├─ docs/                      # 稳定文档；docs/pricing/ 放现行定价表
├─ inputs/                    # 已脱敏回放样本
└─ _attic/                    # 历史归档（MANIFEST.tsv 记录来源，不入库）
```

## 四条主线

1. **协议兼容性探针** — OpenAI / Anthropic / Responses 三协议 30 例，校验状态码、SSE 流、思考块、Tool Calls。
2. **长上下文与高压** — 33k~300k 入参、TPM 打满、EOS 与 FRT/TTFT。
3. **日志审计** — 2.6 亿行日志表精准窗口导出、渠道链路追踪、缓存命中与费用对账。
4. **运营交付** — Excel / Word / PPT 成品。

## 三条最常用命令

```powershell
python scripts/fetch_newapi_logs.py --start "2026-11-01 00:00:00" --end "2026-11-01 23:59:59"
python compatibility_suite/api_compat_probe.py --self-test
python tools/ticket.py new --spec _tasks/spec.xxx.json
```

## 核心纪律

- **查日志必带时间窗**（库表 2.6 亿行，裸查会 504）。
- **问什么测什么**，不顺手扩项、不默认出报告。
- **测试任务先开任务单再派子代理**，回执核验后才算完成 —— 这是防"测 1 项跑成 20 项"的唯一入口。
- 根目录只留 4 个必须留根的脚本，其余进 `scripts/` / `tools/`。
