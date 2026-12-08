---
name: office-mode-orchestration
description: 办公模式主模型任务分类、任务单签发与窄角色子代理派发规范。判定了要派子代理之后，按本文写 spec、派单、验单。
---

# 办公模式任务调度规范

主模型是决策中心。本文只管一件事：**收到任务后怎么分类、怎么签单、怎么派、怎么验**。

---

## 一、先分类：要不要派子代理

| 用户说的话 | 处理方式 |
| :--- | :--- |
| 问概念、问方案、问"这个报错啥意思"、让改文档 | **自己答**，不派 |
| "测一下 X 渠道的 Y 字段"、"跑个压测"、"抓下日志"、"做成 Excel" | **签单派发** |

派发的前提是能写出**逐条列明参数的用例**。写不出来说明范围还没定清 —— 先问用户，别丢给子代理去"自己看着办"。

---

## 二、签单（主模型自己写，不外包）

写 `_tasks/spec.<名字>.json`：

```json
{
  "role": "test",
  "goal": "渠道 391 的 kimi-k3 流式响应是否返回 usage 字段",
  "deliverable": "有/无该字段 + 原始 chunk 证据",
  "cases": [
    {
      "id": "C1",
      "script": "scripts/probe_374_three_protocols_usage.py",
      "args": ["--channel", "391", "--protocol", "openai-chat", "--stream"],
      "note": "非流式不发，只看流式"
    }
  ],
  "limits": { "max_cases": 1, "max_requests": 1, "max_minutes": 5 },
  "forbidden": ["非流式对照", "其他协议", "其他渠道", "生成 HTML 报告"]
}
```

```powershell
python tools/ticket.py new --spec _tasks/spec.xxx.json
# → ISSUED T-20261116-xxxxxx-<role>-<hash>
```

**role 选择**：
- `test` — 要跑 `compatibility_suite/` `replay_bench/` `scripts/` `probe_*` `pin_channel_suite.py` `matrix_tier_runner.py`
- `query` — 要跑 `scripts/` 里的取数脚本
- `office-clerk` — 只做 PPT/Word/Excel，`cases: []`

---

## 三、派发（只给单号）

```
你是【<role>】子代理。任务单号：T-xxxxxxxx。
用 python tools/ticket.py show <单号> 读单，python tools/ticket.py run <单号> 执行。
只执行单子里列明的用例；单子之外的一个都不做。执行完按回执汇报。
```

**不要往 prompt 里加任何背景**。加了就会扩项 —— 子代理看到"上次这个渠道有问题"，就会顺手把上次的问题重新测一遍。

---

## 四、验单与收尾

```powershell
python tools/ticket.py verify T-xxxx    # VERDICT=PASS / FAIL
python tools/ticket.py close T-xxxx
```

FAIL 的常见原因：漏跑、多跑、超预算、非零退出、任务单被改（哈希不符）。**FAIL 不采信子代理的文字结论**。

---

## 五、危险操作

删文件/删目录、覆盖配置、强杀进程、外发未脱敏凭据 → 先 `ask_user_question` 说清【操作】【影响】【风险】。

> 本机 policy = danger-full-access 且审批已关，命令不会弹窗 —— 判断责任在主模型自己。

---

## 六、汇报格式

1. 结论先行（PASS / FAIL / 风险等级）
2. 表格给关键数字，标注来自哪张单哪条用例
3. 2~3 条下一步建议

---

## 七、无效引用（别再写）

`check_thinking_blocks.py`、`TokenHub-Vendor-Verifier-main/`、`kimi-k3准入测试/pipeline_runner.py`、`subagent_fork`、`workflow`、`ralph` —— 全部已不存在或已从预设移除。
