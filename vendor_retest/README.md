# 整改建议复测套件（vendor_retest）

把两份供应商整改建议文档里的**每一条差异项**转成可执行、可判定的用例。

| 来源文档 | 覆盖 | 明确不做 |
| :--- | :--- | :--- |
| `整改建议_deepseek-v4.1-flash_20261120_0943.md` | §3 Anthropic tool_use、§4 缓存类型识别、§4 Responses 多轮、§5 联网搜索 | §2 无效模型 503 状态码、§6.2 性能 14 项 |
| `整改建议_glm-5.3_20261120_0937.md` | §3 推理挤占预算、§4 思考开关实效、§5 联网搜索 | §2 无效模型 503 状态码 |

两项排除是用户指定：**错误模型 503 不做**、**性能项不纳入**。套件用 `--self-test` 硬性守住这两条（含无效模型名或落在 perf 组的用例一律自检失败）。

---

## 1. 设计原则

**一、每个缺陷配一个「能证伪」的对照臂。**
单项请求通过不等于能力存在。例如「缓存命中」若只测一次，返回 `cached_tokens=0` 可能是首轮正常写入；所以配 C1（写）→C2（应读）→C3（换前缀不应命中）三条，C3 用来排除「随便报个命中数」的假实现。

**二、取证不足时不下结论。**
判定器返回三态而不是两态：
- `PASS` 达标
- `FAIL` 未达标（有明确反证）
- `OBSERVE` 需人工判读（拿到了报文但证据不足以定性）

例如 Anthropic `tools` 不带 `tool_choice` 时模型有权不调工具，A1 骑墙就记 OBSERVE，判定交给强制调用的 A2。glm 思考开关单臂无法证明实效，T1/T2/T3 三臂都记 OBSERVE，由人工横向比对——这正对应文档里「未验证」的原始结论。

**三、判定口径对齐整改文档的原文断言。**
不自己发明标准。缓存看 `prompt_tokens_details.cached_tokens` / `cache_read_input_tokens`；多轮看第二轮能否复述首轮的「蓝月亮」；预算项看 `10–30 个汉字` 这条原始约束（`min_cjk`/`max_cjk`）。

**四、不联网也能验证套件本身。**
`--self-test` 用合成报文逐条回归 8 个判定器，正例误判、反例漏判都会被抓出来。改判定逻辑先跑它。

---

## 2. 用例矩阵（22 条 / 6 组）

### A 组 · Anthropic 工具调用 tool_use 块（deepseek §3）

| ID | 请求 | 判定 |
| :--- | :--- | :--- |
| A1 | `POST /v1/messages`，带 `get_weather`，**不传** `tool_choice` | OBSERVE：仅复现文档原始证据 |
| A2 | 同上 + `tool_choice={"type":"any"}` 强制调用 | **FAIL** 若无 `tool_use` 块 / 工具名不符 / `input` 缺 `location` / `stop_reason≠tool_use` |
| A3 | 同上 + `tool_choice={"type":"tool","name":"get_weather"}` | 同上，与 A2 互为印证 |

文档 §3.1 的证据是「HTTP 200 + 只有 text 块 + `stop_reason=end_turn`」。A1 原样复刻该请求；但模型此刻可以不调工具，所以**单独 A1 不能定缺陷**。A2/A3 用协议提供的强制开关把「模型的自由选择」排除掉——强制了还不给 `tool_use`，才是适配层的字段映射缺口。A2 过而 A3 不过，则进一步指向「按名指定工具」的映射分支。

注意 `input_schema` 字段名是 Anthropic 协议原文，**不是** OpenAI 的 `parameters`。请求体里若误写 `parameters`，网关无法识别工具契约，会伪装成「模型不想调工具」。

### C 组 · 缓存类型识别与命中记账（deepseek §4.1）

| ID | 请求 | 判定 |
| :--- | :--- | :--- |
| C1 | chat，长 system 前缀（140 行 ≈ 8k 字符），第 1 次 | 基线取证：记 `cached_tokens` / 缓存写入字段 |
| C2 | **与 C1 请求体逐字节相同**，第 2 次 | **FAIL** 若 `cached_tokens=0` 且无写入；只写不读也 FAIL |
| C3 | chat，**换成长度相同但内容不同的前缀** | **OBSERVE** 若仍报命中（命中非真实统计）；PASS 若 `cached_tokens=0` |
| C4 | messages，`system` 用 `cache_control:{type:ephemeral}` 显式断点，第 1 次 | 基线取证：`cache_creation_input_tokens` |
| C5 | 与 C4 同体，第 2 次 | 看 `cache_read_input_tokens` |

C1/C2 的逐字节相同由 `--self-test` 强制校验（比对 `sort_keys` 后的 JSON），防止后续改用例时不小心让两臂漂移。

前缀由 `long_prefix(seed)` 确定性生成：同 seed 每次逐字节一致，`seed=11` 与 `seed=97` 互不共享前缀。140 行的长度是为了越过常见缓存最小阈值（1024 token 量级），太短会得到「本来就不该缓存」的假阴性。

C4/C5 的价值在于分辨两种失败：chat 自动缓存不记账，可能只是「自动缓存未开」；而 Anthropic 协议**显式**打了 `cache_control` 断点仍然不记录，才是适配层把该字段丢了。

### R 组 · Responses previous_response_id 多轮（deepseek §4.1 / glm §3）

| ID | 请求 | 判定 |
| :--- | :--- | :--- |
| R1 | `/v1/responses`，"请记住这个颜色：蓝月亮。只回复 ok。"，`max_output_tokens=512` | 基线，并提取 `id` 供 R2 引用 |
| R2 | 带 `previous_response_id`（取自 R1 的 `id`）问「我刚才让你记住的颜色是什么？」 | **PASS** 正文含「蓝月亮」；**FAIL** 4xx / 正文为空 / 不含该词 |
| R3 | `previous_response_id` 填一个不存在的 id | **FAIL** 若返回 200（参数根本没被读） |

R1 的预算给 **512 而非文档里的 64**。这是刻意的：文档跑 64 时 glm 侧撞上 `incomplete_details.reason=max_output_tokens`，正文为空——那是 B 组（预算挤占）的问题，会污染多轮判定。把预算放宽，两件事才能各归各因。

R3 是全套件的关键对照：如果随便编一个 id 也返回 200，说明网关压根没查这个参数，那么 R2 即使通过也毫无意义。

`{{case:R1.resp_id}}` 由 runner 在 R1 返回后注入，`--dry-run` 时显示为占位符 `<R1.resp_id>`。

### W 组 · 联网搜索引用有效性（deepseek §5 / glm §5）

| ID | 请求 | 判定 |
| :--- | :--- | :--- |
| W1 | chat + `web_search_options={search_context_size:"low"}` | 三态，见下 |
| W2 | 同上，`high` 档 | 三态；与 W1 比 `prompt_tokens` 体量，看档位是否被读 |
| W3 | 不带 `web_search_options` | 基线取证 |

三态判定：
- **FAIL**：正文命中「无法联网 / 不能搜索 / 没有网络访问 / 无法实时…」等明文声明 → 检索未发生（glm 文档 §5.1 的实证）
- **PASS**：返回 `annotations` 检索标注 → 引用可核验
- **OBSERVE**：只有 URL 没有标注 → 无法区分真实检索与模型生成（deepseek 文档 §5.2 的疑问）

W3 是对照：裸请求若也吐出同源链接、内容雷同，说明 W1 的链接是模型编的。

### B 组 · 推理内容挤占输出预算（glm §3）

| ID | 请求 | 判定 |
| :--- | :--- | :--- |
| B1 | chat，`max_completion_tokens=64`，要求 10–30 汉字描述春天 | 正文为空 / 超区间 / 被截断 → FAIL |
| B2 | 同上，`512`（**文档实证失败档位**） | 同上，关键判定臂 |
| B3 | 同上，`4096`（宽预算对照） | 同上 |
| B4 | Responses，`max_output_tokens=64`，只回复 ok | 正文空 → FAIL；`incomplete_details.reason` 一并取证 |

B3 的作用是把「预算分配不合理」与「模型能力缺失」分开：宽预算下正文正常，才能把 B1/B2 归因为推理 token 抢占了正文预算。B1/B2/B3 各自独立判 FAIL，不依赖相对比较。

### T 组 · 思考开关实效（glm §4）

| ID | 请求 | 判定 |
| :--- | :--- | :--- |
| T1 | chat，`reasoning_effort="minimal"`，鸡兔同笼题，`max_tokens=2048` | OBSERVE，记 `reasoning_tokens` 与 reasoning 字符数 |
| T2 | 同上，`high` | OBSERVE，同题同预算，仅差档位 |
| T3 | 同上，**不传** `reasoning_effort` | OBSERVE，判断默认档是开还是关 |
| T4 | 非法值 `__invalid_effort_probe__` | **OBSERVE** 若 200（参数被网关吞掉） |

全组刻意不下 PASS/FAIL：文档 §4.1 的原始结论就是「未验证」，单点响应无法证明开关实效。三臂齐跑后人工比对 `reasoning_tokens` 的梯度：`minimal < 默认 < high` 才说明档位真实生效。T4 是旁证——非法值都被接受，说明网关没解析这个字段，此时 T1/T2 的差异不能归因于档位。

---

## 3. 判定器与取证字段

| 判定器 | 用于 | 关键字段 |
| :--- | :--- | :--- |
| `anth_tooluse` | A1–A3 | `content[].type/name/input`、`stop_reason` |
| `cache_hit` | C2/C3/C5 | `prompt_tokens_details.cached_tokens`、`cache_read_input_tokens` |
| `resp_chain` | R2 | `output[].content[].text` |
| `reject_probe` | R3/T4 | HTTP 状态、`error.code`、`error.param` |
| `websearch` | W1/W2 | `annotations`、正文 URL、`usage.web_search_requests` |
| `reason_budget` | B1–B4 | 正文汉字数、`finish_reason` / `incomplete_details.reason`、`reasoning_tokens` |
| `think_switch` | T1–T3 | `reasoning_tokens`、`reasoning_content` 字符数 |
| `record` | C1/C4/R1/W3 | 全套 usage，仅取证不判定 |

判定器按协议取字段：chat 从 `choices[].message`，messages 从 `content[]` 的 text 块，responses 从 `output[]` 里 `type=message` 的 `output_text`。三套协议字段名完全不同，混用会得到「正文为空」的假结论。

---

## 4. 用法

```powershell
# 离线自检（不联网，改判定逻辑后必跑）
python vendor_retest/run_vendor_retest.py --self-test

# 看将发出的请求体（不联网）
python vendor_retest/run_vendor_retest.py --dry-run --model glm-5.3

# 真实复测
python vendor_retest/run_vendor_retest.py --channel 455 --model glm-5.3
python vendor_retest/run_vendor_retest.py --channel 414 --model deepseek-v4.1-flash

# 只跑某组 / 某几条
python vendor_retest/run_vendor_retest.py --channel 455 --model glm-5.3 --group anth_tooluse
python vendor_retest/run_vendor_retest.py --channel 414 --model deepseek-v4.1-flash --only R1 --only R2 --only R3
```

凭据只从 `PINDU_CN_TOKEN` / `NEWAPI_ADMIN_KEY`（环境变量 → 注册表 → `.secrets/sites.env`）读取，命令行不接受明文 Key。`--channel N` 按 NewAPI 惯例拼成 `<base>-N`。

产出写 `_tasks/vendor_retest/<model>_<时间戳>.json`：逐 case 的 verdict / reason / evidence / 响应头 / 原始报文（截 20k 字符）。控制台只打判定表，不出 HTML。

请求量参考：全套 22 请求；A 组 3、C 组 5、R 组 3、W 组 3、B 组 4、T 组 4。

---

## 5. 派发给测试子代理前的一步

`tools/ticket.py` 的 `ROLE_ROOTS["test"]` 目前不含 `vendor_retest/`，子代理拿单跑会被白名单拒掉。要让本套件可派单，需要在 `tools/ticket.py:66-73` 的 test 元组里加一行：

```python
    "test": (
        "compatibility_suite/",
        "replay_bench/",
        "scripts/",
        "vendor_retest/",      # ← 新增
        "probe_",
        ...
    ),
```

这属于治理层改动，本次未擅自修改。未改之前，套件由主代理直接执行。
