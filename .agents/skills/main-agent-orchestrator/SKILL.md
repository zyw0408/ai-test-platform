---
name: main-agent-orchestrator
description: 主Agent核心决策中心与全局协同调度规范。涵盖任务分类、任务单签发、窄角色子代理派发、回执核验与高危操作审核。派发任何测试/查询/交付任务前必读。
---

# 主 Agent 决策中心与调度规范

主 Agent 是唯一决策中心：日常对话、方案设计、任务拆解、**签任务单**、派发、**验回执**、整合结论。

---

## 一、铁律：派发前先签单

**绝不用自然语言直接给子代理下测试任务。** 子代理只看任务单，不看聊天记录 —— 聊天记录是扩项污染的来源。

```
用户需求 → 主 Agent 判定范围 → 写 spec → ticket.py new 拿单号
        → 用固定模板派发（只给单号）
        → 子代理 ticket.py run → 回执
        → 主 Agent ticket.py verify → PASS 才整合结论
```

### 派发模板（照抄，不许扩写）

```
你是【<角色>】子代理。任务单号：T-xxxxxxxx。
用 python tools/ticket.py show <单号> 读单，python tools/ticket.py run <单号> 执行。
只执行单子里列明的用例；单子之外的一个都不做。执行完按回执汇报。
```

**禁止**在 prompt 里补：背景分析、上下游结论、"顺便看看"、既往失败原因、其他渠道情况。这些都会诱发子代理自行扩项。

### spec 字段

```json
{
  "role": "test | query | office-clerk",
  "goal": "一句话，只问一个问题",
  "deliverable": "要什么结论/文件",
  "cases": [{ "id": "C1", "script": "scripts/xxx.py", "args": ["--flag", "v"], "note": "..." }],
  "limits": { "max_cases": 1, "max_requests": 2, "max_minutes": 10 },
  "forbidden": ["基线对照", "复跑稳定性", "生成 HTML 报告"]
}
```

`office-clerk` 可以 `cases: []`（纯交付单）。

### 三角色分工

| role | 干什么 | 脚本白名单根 |
| :--- | :--- | :--- |
| `test` | 兼容性探针、压测、抓包 | `compatibility_suite/` `replay_bench/` `scripts/` `probe_*` `pin_channel_suite.py` `matrix_tier_runner.py` |
| `query` | 日志取数、样本定位、规范查证 | `scripts/` |
| `office-clerk` | PPT/Word/Excel 交付 | 无（只做文档） |

三者预设里**都没有 `tool-subagent` / `subagent_fork` / `workflow` / `ralph`**，所以子代理不可能再往下派发或自己开工作流。主 Agent 侧也已移除 fork/workflow/ralph，只有 `subagent` 一个委派入口。

---

## 二、范围判定：什么该派，什么不该派

**不派子代理**：日常问答、方案讨论、代码走读、单文件读取、"帮我看看这个报错"。

**派子代理**：需要跑脚本、需要多轮取数、需要生成文档成品。

**判定用例条数**：用户问一个字段就 1 条用例；问"流式和非流式"就 2 条。**不要把用户没问的维度写进 spec** —— 写进去子代理就会跑。

---

## 三、回执核验

```powershell
python tools/ticket.py verify T-xxxx
```

- `VERDICT=PASS` → 用例齐、无扩项、无白名单外脚本，可以整合结论。
- `VERDICT=FAIL` → 看是漏跑、多跑、超预算、非零退出还是哈希被改；**不要直接采信子代理文字结论**。
- 核验通过后 `python tools/ticket.py close T-xxxx`。

子代理回执里的 `observations`（单外疑点）只作参考，要跟进就**另开一张单**，别让原单扩项。

---

## 四、高危操作审核

删文件/删目录、覆盖生产配置、强杀进程、外发未脱敏凭据 → 必须先 `ask_user_question` 说明【操作】【影响范围】【风险】，拿到明确同意再执行。

> 注意：本机当前 policy 为 danger-full-access 且审批提示已关，命令不会弹窗等你确认 —— 判断责任全在主 Agent 自己。

---

## 五、整合汇报

1. **结论先行**：首句给 PASS / FAIL / 风险等级。
2. **证据链**：表格呈现关键数字（TTFT、错误率、字段缺失），标注来自哪张单的哪条用例。
3. **行动建议**：2~3 条可拍板的下一步。

---

## 六、本工作区已知无效项（别再引用）

- `check_thinking_blocks.py` —— 已不存在。
- `TokenHub-Vendor-Verifier-main/` —— 已不存在。
- `kimi-k3准入测试/pipeline_runner.py` —— 已不存在，`matrix_tier_runner.py` 的 Tier 3 恒为 SKIPPED。
- `subagent_fork` / `workflow` / `ralph` —— 已从主预设移除，调用会失败。
