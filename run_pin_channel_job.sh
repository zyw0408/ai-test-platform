#!/usr/bin/env bash
# =============================================================================
# run_pin_channel_job.sh — Jenkins 主站定渠道测试执行入口
# -----------------------------------------------------------------------------
# 设计要点：
#   1. 只依赖 Jenkins 内置 freestyle shell，不依赖 pipeline/credentials 插件
#      （当前 19 个插件中无 workflow-aggregator，声明式 Jenkinsfile 不可用）。
#   2. 凭据一律从环境变量读取，绝不落盘、绝不出现在日志中：
#        NEWAPI_ADMIN_ACCESS_TOKEN  管理员 PAT  -> /api/* 管理接口
#        NEWAPI_ADMIN_KEY           管理员 SK   -> /v1/* 推理（拼 -<渠道号>）
#        环境变量缺失时回退读取 Jenkins 构建参数 PAT / ADMIN_KEY。
#   3. 工作区 /workspace 为只读挂载，故先复制脚本到 $WORKSPACE 再执行。
#   4. 退出码原样透传，供 Jenkins 判定构建结果。
# =============================================================================
set -uo pipefail

SRC_DIR="${SRC_DIR:-/workspace}"
WORK="${WORKSPACE:-$PWD}"

# ---- 参数（Jenkins 构建参数 -> 环境变量，允许 shell 直接调用时覆盖） ----
# 全部占位化：令牌/模型名/渠道号/用例号都由外部注入，本脚本内不含任何业务常量。
TARGET_NAME="${TARGET_NAME:-${TARGET:-}}"                       # 可选：pin_targets.json 中的目标名
TARGET_CHANNEL_ID="${TARGET_CHANNEL_ID:-${CHANNEL_ID:-${CHANNELS:-}}}"
MODEL_NAME="${MODEL_NAME:-${MODELS:-}}"
TEST_CASES="${TEST_CASES:-${CASES:-}}"                            # 用例号，逗号分隔；空=全部 30 例
MODEL_MATCH="${MODEL_MATCH:-}"                                     # 模型匹配模式：exact/iexact/normalized/contains/fuzzy/any
MODEL_MATCH_MIN_SCORE="${MODEL_MATCH_MIN_SCORE:-}"                 # fuzzy 相似度阈值
PRECHECK_ONLY="${PRECHECK_ONLY:-false}"                            # true=只校验渠道号与模型名是否对得上
TEST_STRATEGY="${TEST_STRATEGY:-${STRATEGY:-full}}"
MIN_PASS_RATE="${MIN_PASS_RATE:-90.0}"
TEST_TIMEOUT="${TEST_TIMEOUT:-180}"
GATEWAY_URL="${GATEWAY_URL:-https://pinducloud.com.cn}"
OUT_DIR="${OUT_DIR:-$WORK/reports}"
TARGETS_FILE="${TARGETS_FILE:-$WORK/pin_suite_src/pin_targets.json}"

# ---- 凭据注入：环境变量 > 构建参数 > 容器内 env 文件（按优先级回退） ----
# 说明：当前 Jenkins 仅装 19 个插件，无 credentials-binding / env-inject，
#       故凭据以「环境变量」为首选；若未注入，再读取持久化卷内的 env 文件。
ENV_FILE="${PIN_ENV_FILE:-/var/jenkins_home/pin_channel.env}"
if [ -f "$ENV_FILE" ]; then
  set -a
  # shellcheck disable=SC1090
  . "$ENV_FILE"
  set +a
fi

if [ -z "${NEWAPI_ADMIN_ACCESS_TOKEN:-}" ] && [ -n "${PAT:-}" ]; then
  export NEWAPI_ADMIN_ACCESS_TOKEN="$PAT"
fi
if [ -z "${NEWAPI_ADMIN_KEY:-}" ] && [ -n "${ADMIN_KEY:-}" ]; then
  export NEWAPI_ADMIN_KEY="$ADMIN_KEY"
fi

echo "=========================================================================="
echo "🎯 Jenkins 主站定渠道测试 (Pinned-Channel Gate)"
echo "🏷️ 预置目标 : ${TARGET_NAME:-(未使用)}"
echo "📌 目标渠道 : ${TARGET_CHANNEL_ID:-(未指定)}"
echo "🧠 模型     : ${MODEL_NAME:-(自动取渠道首个模型)}"
echo "🧪 用例     : ${TEST_CASES:-(由注册表决定 / 默认全部 30 例)}"
echo "⏱️ 策略     : ${TEST_STRATEGY} | 门禁 ${MIN_PASS_RATE}% | 超时 ${TEST_TIMEOUT}s"
echo "🔍 模型匹配 : ${MODEL_MATCH:-(注册表/默认 exact)}$([ "${PRECHECK_ONLY,,}" = "true" ] && echo ' | 仅预检')"
echo "🌐 网关     : ${GATEWAY_URL}"
echo "📁 工作目录 : ${WORK}"
echo "🔑 PAT      : $([ -n "${NEWAPI_ADMIN_ACCESS_TOKEN:-}" ] && echo 已注入 || echo 缺失)"
echo "🔑 管理员SK : $([ -n "${NEWAPI_ADMIN_KEY:-}" ] && echo 已注入 || echo 缺失)"
echo "=========================================================================="

# --target 模式允许省略渠道号（渠道号从注册表读取）
if [ -z "${TARGET_NAME// /}" ] && [ -z "${TARGET_CHANNEL_ID// /}" ]; then
  echo "[ERROR] 未指定测试目标：请设置构建参数 CHANNELS（渠道号），或 TARGET_NAME（注册表目标名）。"
  exit 10
fi
if [ -n "${TARGET_NAME// /}" ] && [ -z "${TARGET_CHANNEL_ID// /}" ]; then
  echo "[INFO] 使用注册表目标 [${TARGET_NAME}]，渠道号与模型名将从注册表读取。"
fi
if [ -z "${NEWAPI_ADMIN_ACCESS_TOKEN:-}" ]; then
  echo "[ERROR] 缺少管理员 PAT：请在 Jenkins 环境变量中配置 NEWAPI_ADMIN_ACCESS_TOKEN。"
  exit 2
fi
if [ -z "${NEWAPI_ADMIN_KEY:-}" ]; then
  echo "[ERROR] 缺少管理员 SK Key：请在 Jenkins 环境变量中配置 NEWAPI_ADMIN_KEY（sk- 开头）。"
  exit 2
fi

# ---- 复制测试资产到可写工作区（/workspace 为只读挂载） ----
cd "$WORK" || exit 2
rm -rf "$WORK/pin_suite_src"
mkdir -p "$WORK/pin_suite_src"

for item in pin_channel_suite.py compatibility_suite; do
  if [ -e "$SRC_DIR/$item" ]; then
    cp -r "$SRC_DIR/$item" "$WORK/pin_suite_src/"
  else
    echo "[WARN] 未找到 $SRC_DIR/$item，跳过"
  fi
done

# 目标注册表：优先已提交的 pin_targets.json，缺失时用模板兜底
for item in pin_targets.json pin_targets.example.json; do
  if [ -e "$SRC_DIR/$item" ]; then
    cp -f "$SRC_DIR/$item" "$WORK/pin_suite_src/" && echo "[INFO] 已加载目标注册表 $item"
  fi
done

cd "$WORK/pin_suite_src" || exit 2
mkdir -p "$OUT_DIR"

# ---- 执行测试套件 ----
SUITE_ARGS=()
if [ -n "${TARGET_NAME// /}" ]; then
  SUITE_ARGS+=(--target "$TARGET_NAME")
else
  SUITE_ARGS+=(--channel "$TARGET_CHANNEL_ID")
  [ -n "${MODEL_NAME// /}" ] && SUITE_ARGS+=(--model "$MODEL_NAME")
  [ -n "${TEST_CASES// /}" ] && SUITE_ARGS+=(--cases "$TEST_CASES")
fi
[ -f "$TARGETS_FILE" ] && SUITE_ARGS+=(--targets-file "$TARGETS_FILE")
# 模型匹配策略：留空则用注册表配置或脚本默认(exact)
[ -n "${MODEL_MATCH// /}" ] && SUITE_ARGS+=(--model-match "$MODEL_MATCH")
[ -n "${MODEL_MATCH_MIN_SCORE// /}" ] && SUITE_ARGS+=(--model-min-score "$MODEL_MATCH_MIN_SCORE")
case "${PRECHECK_ONLY,,}" in
  true|1|yes|y) SUITE_ARGS+=(--precheck-only) ;;
esac

python3 pin_channel_suite.py \
  "${SUITE_ARGS[@]}" \
  --base-url "$GATEWAY_URL" \
  --strategy "$TEST_STRATEGY" \
  --min-pass-rate "$MIN_PASS_RATE" \
  --timeout "$TEST_TIMEOUT" \
  --out-dir "$OUT_DIR"
RC=$?

# ---- 回传报告到 Jenkins 工作区根，便于归档 ----
if [ -d "$OUT_DIR" ]; then
  cp -f "$OUT_DIR"/*.html "$WORK/" 2>/dev/null || true
  cp -f "$OUT_DIR"/*.md   "$WORK/" 2>/dev/null || true
  cp -f "$OUT_DIR"/*.json "$WORK/" 2>/dev/null || true
  echo "---- 报告文件 ----"
  ls -1 "$WORK"/*.html "$WORK"/*.md 2>/dev/null || true
fi

echo "---- 构建退出码: $RC ----"
exit $RC
