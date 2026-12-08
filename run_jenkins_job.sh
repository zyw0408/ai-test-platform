#!/bin/bash
set -e

export PYTHONIOENCODING=utf-8
export PYTHONUNBUFFERED=1

JOB_NAME="${JOB_BASE_NAME:-Test-Job}"
CHANNELS="${CHANNELS:-xunlitec,pindu}"
MODELS="${MODELS:-kimi-k3,glm-5.3}"
STRATEGY="${STRATEGY:-smoke_only}"
MIN_PASS_RATE="${MIN_PASS_RATE:-90.0}"

echo "========================================================="
echo "🚀 启动任务: ${JOB_NAME}"
echo "🌐 测试渠道: ${CHANNELS} | 模型: ${MODELS}"
echo "⏱️ 执行策略: ${STRATEGY}"
echo "📊 门禁阈值: 最低通过率 ${MIN_PASS_RATE}%"
echo "========================================================="

# 精准秒级同步核心测试代码与用例（跳过GB级别大文件）
cp -f /workspace/matrix_tier_runner.py . 2>/dev/null || true
[ -f "/workspace/测试参数和key.env" ] && cp -f "/workspace/测试参数和key.env" .
[ -f "/workspace/.env" ] && cp -f "/workspace/.env" .
[ -d "/workspace/compatibility_suite" ] && rm -rf compatibility_suite && cp -r "/workspace/compatibility_suite" .
[ -d "/workspace/kimi-k3准入测试" ] && rm -rf "kimi-k3准入测试" && cp -r "/workspace/kimi-k3准入测试" .
[ -d "/workspace/replay_bench" ] && rm -rf replay_bench && cp -r "/workspace/replay_bench" .
[ -d "/workspace/inputs" ] && rm -rf inputs && cp -r "/workspace/inputs" .

if [ "${SELF_TEST_DRY_RUN}" = "true" ]; then
  CMD="python3 matrix_tier_runner.py --self-test --strategy \"${STRATEGY}\""
else
  CMD="python3 matrix_tier_runner.py --channels \"${CHANNELS}\" --models \"${MODELS}\" --strategy \"${STRATEGY}\" --min-pass-rate \"${MIN_PASS_RATE}\""
  if [ "${FAIL_ON_ERROR}" = "true" ]; then
    CMD="${CMD} --fail-on-error"
  fi
fi

echo "▶ 执行指令: ${CMD}"
eval ${CMD}

if [ -f "matrix_summary.md" ]; then
  echo ""
  echo "==================== [ 矩阵执行看板汇总 ] ===================="
  cat matrix_summary.md
  echo "=============================================================="
fi

echo ""
echo "========================================================="
echo "🎉 测试执行完成，大盘与报告已就绪！"
echo "========================================================="
