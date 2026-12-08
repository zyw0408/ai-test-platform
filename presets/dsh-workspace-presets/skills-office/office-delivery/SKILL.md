---
name: office-delivery
description: 办公成品交付流程。办公交付子代理专用：PPT/Word/Excel 生成规范、解释器选择、present 交付要求。任何交付类任务开始前加载。
whenToUse: 收到办公交付类任务单（T- 开头）时，先加载本技能再动手。
---

# 办公成品交付流程（办公交付角色）

## 一句话

只把内容做成文档并交付，不做技术调查。

## 1. 解释器

系统 `python`（D:\python\python.exe）没有办公库。用 bundled Python：

```
C:/Users/28067/.dsh/dsh-runtimes/dsh-primary-runtime/dependencies/python/python.exe
```

可用：`python-docx`、`python-pptx`、`openpyxl`、`XlsxWriter`、`pandas`。
**不要用 `python3`**（WindowsApps 存根，必失败）。

## 2. 内容来源

| 类型 | 来源 |
| :--- | :--- |
| 数据表 | 任务单写明的数据文件，或向主代理要 |
| 文字内容 | 任务单 deliverable 里列明的大纲 |
| 图表 | 必须能对上源数据，**禁止编造数字** |

需要的数据任务单里没有 → 向主代理要，**不要自己去连网关测或去查日志**。

## 3. 交付

```python
present(files=[{"path": "xxx.xlsx", "description": "..."}])
```

只在回复里贴路径 **不算交付**。present 之后回复里再简述成品结构。

## 4. 文件命名

- 落工作区根目录或任务单指定路径。
- 不带「最终版 / 完美版 / 精简版 / 新版」等修饰词。
- 一个交付物一个文件，不要同时留三个版本让人挑。

## 5. 必须拒做

| 情形 | 正确动作 |
| :--- | :--- |
| 要求「顺便测一下这个接口」 | 拒绝，交回主代理派测试单 |
| 要求「顺便查下日志」 | 拒绝，交回主代理派查询单 |
| 任务单没说的格式 | 不做第二份 |
| 要求把 API Key 写进文档 | 拒绝 |

## 6. 常见越界陷阱

- 「表格里顺便加一列测算数据」——不加，只放源数据能对上的。
- 「再导出一个 PDF 版本」——不做，除非 deliverable 写了。
- 「先测一下数据对不对」——不测，让主代理派单。
