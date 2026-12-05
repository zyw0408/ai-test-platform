# kimi-k3 · 运行说明

三份脚本分工不同，建议顺序：**先指导功能自测，再完整功能检测（可选），最后压测**。

## 脚本说明

按 **单模型、默认参数** 粗算 Token（实际以网关账单为准；思考长度、缓存命中、分布采样会浮动）。`--dry-run` 无真实 Token。

### `kimi-k3/test_functional.py` · 指导文档功能自测（推荐先跑）

严格对应 `Kimi-k3自测指导.md` 的功能范围：连通性、协议完整性、图/视频、Tool Call / tool_choice、思考（默认开启 + 至少一种开关）、结构化输出、`reasoning_effort`、审核滤网（人工确认）。产出轻量 HTML 报告。

依赖同目录 `http_client.py`（封装 `test_kimi_k3_models.py` 的请求工具）。

| 模式 | 大约请求数 | 输入 Token（约） | 输出 Token（约） |
|------|------------|------------------|------------------|
| `--dry-run` | 0 | 0 | 0 |
| `--yes` | ~20～25 | 数千～1 万级 | 数千～2 万级 |

结果目录：`results/kimi-k3-guidance/{SUPPLIER_NAME}/functional-<时间戳>/`（`report.html`、`summary.json`、`inputs.txt`）

### `kimi-k3/test_kimi_k3_models.py` · 完整功能检测

在指导功能项之外，额外覆盖采样参数约束、Prefix Cache 命中率等接入能力项。产出能力项报告（HTML/JSON）。不是压吞吐。

| 模式 | 大约请求数 | 输入 Token（约） | 输出 Token（约） |
|------|------------|------------------|------------------|
| `--dry-run` | 0 | 0 | 0 |
| `--yes`（完整） | ~60 | ~1.5～2 万 | 1～3 万 |

说明：思考探针（`max_tokens=2048`）与缓存长前缀（约 2k×6 轮）占大头，随实际 completion 波动。

### `kimi-k3/test_kimi_k3_perf_32k.py` · 32k 性能压测

按约 **32k 输入 / 300 输出** 的多轮会话压吞吐与延迟，采用 MTB（Multi-turn Benchmark）等价方法。

**完整模式发压模型**：会话按到达率爬坡（默认 0.08→1 sess/s、600s）自然形成并发，无固定并发数。

**停止条件**（报告 `stop_reason` 字段）：
- `target_tpm_reached`：60s 滑窗 Peak TPM 达到 `--target-tpm`（默认 1000 万）
- `ttft_sla_exceeded`：累计 TTFT P50 超过 `--ttft-sla-ms`（默认 15000 ms）
- `max_requests_reached`：达到 `--max-requests`（默认 1200，仅作兜底）——若未达标就触发，报告 notes 会提示，按需调大重跑

| 模式 | 默认规模 | prompt 累加（账单口径） | completion 累加 |
|------|----------|-------------------------|-----------------|
| `--dry-run` | 编排演练 | 0 | 0 |
| `--yes`（完整） | 最多 1200 请求 · Peak TPM 爬至 target | **按账单**（缓存后远小于原始累加） | **约 30 万～42 万（视通道爬坡快慢，受 `--max-requests` 上限约束）** |

完整模式爬坡约 600s。默认 `target_tpm=1000 万`；网关配额更低时用 CLI 下调 `--tpm-end` / `--target-tpm`。

**建议**：`test_functional.py --dry-run` → `test_functional.py --yes` →（可选）`test_kimi_k3_models.py --yes` → 最后 `test_kimi_k3_perf_32k.py --yes`。

## 目录结构

脚本在 `kimi-k3/`，依赖与其**同级**的 `common/`、`fixtures/`（不要只拷脚本目录）。

```
Kimi-K3基准测试指导/
├── README.md
├── Kimi-k3自测指导.md
├── common/
│   ├── latency_metrics.py
│   ├── report_footer.py
│   └── assets/echarts.min.js
├── fixtures/
│   ├── tiny.png
│   └── tiny.mp4
├── results/
└── kimi-k3/
    ├── http_client.py
    ├── test_functional.py
    ├── test_kimi_k3_models.py
    └── test_kimi_k3_perf_32k.py
```

| 目录 / 文件 | 是否需要 | 说明 |
|------|----------|------|
| `common/` | **压测必选** | `test_kimi_k3_perf_32k.py` 依赖 `common.*`；缺则压测启动失败 |
| `fixtures/` | **功能必选** | 图视频样例；`test_functional.py` / `test_kimi_k3_models.py` 均会读取 |
| `kimi-k3/http_client.py` | **指导功能必选** | 仅 `test_functional.py` 导入；缺则指导功能自测无法启动 |
| `common/assets/` | 建议带上 | 仅压测报告图表；缺则 HTML 改用 CDN |

## 运行参数

- Python **3.10+**（标准库即可）
- 推荐在命令前临时注入环境变量（只作用于该次进程，不必 `export`）：

| 变量 | 说明 | 默认 |
|------|------|------|
| `API_KEY` | 网关密钥（真实跑测必填；`--dry-run` 可不设） | — |
| `BASE_URL` | OpenAI 兼容 Base（可带或不带 `/v1`，脚本会拼路径） | `https://your-gateway.example` |
| `SUPPLIER_NAME` | 结果子目录名 | `unknown` |
| `MODEL` | 默认模型（也可用 `--model`） | `kimi-k3` |

```bash
SUPPLIER_NAME='your-name' API_KEY='sk-XXXX' BASE_URL='https://your-gateway.example/v1' \
  python3 test_functional.py --yes
```

也可改用 `--api-key` / `--base-url` / `--supplier-name`（完整功能检测与压测脚本支持；指导功能自测主要用环境变量）。

## 运行模式

| 开关 | 含义 |
|------|------|
| `--dry-run` | 不发真实 HTTP，本地桩数据，零费用 |
| `--yes` | 确认费用；**仅完整模式**需要 |

| 模式 | 命令 | 真实请求 | 要 `--yes` |
|------|------|----------|------------|
| 本地演练 | `--dry-run` | 否 | 否 |
| 完整 | `--yes` | 是 | **是** |

## 指导功能自测 · `test_functional.py`

```bash
cd kimi-k3

python3 test_functional.py --dry-run

SUPPLIER_NAME='your-name' API_KEY='sk-XXXX' BASE_URL='https://your-gateway.example/v1' \
  python3 test_functional.py --yes
```

结果：`results/kimi-k3-guidance/{SUPPLIER_NAME}/functional-*/`（`report.html`、`summary.json`、`inputs.txt`）

## 完整功能检测 · `test_kimi_k3_models.py`

```bash
cd kimi-k3

python3 test_kimi_k3_models.py --dry-run

SUPPLIER_NAME='your-name' API_KEY='sk-XXXX' BASE_URL='https://your-gateway.example/v1' \
  python3 test_kimi_k3_models.py --yes
```

结果：`results/kimi-k3/{SUPPLIER_NAME}/run-*/`（`summary.json`、`kimi-k3-model-test-report.html` 等）

## 32k 压测 · `test_kimi_k3_perf_32k.py`

```bash
cd kimi-k3

python3 test_kimi_k3_perf_32k.py --dry-run

SUPPLIER_NAME='your-name' API_KEY='sk-XXXX' BASE_URL='https://your-gateway.example/v1' \
  python3 test_kimi_k3_perf_32k.py --yes
```

结果：`results/kimi-k3-perf-32k/{SUPPLIER_NAME}/run-*/`（`perf-32k-report.html` / `.json`、`benchmark-results.txt`）
