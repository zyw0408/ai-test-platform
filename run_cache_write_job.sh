#!/usr/bin/env bash
# =============================================================================
# run_cache_write_job.sh — Jenkins 缓存写入测试执行入口
# -----------------------------------------------------------------------------
# 被测对象：scripts/pindu_cache_write_test.py
#   【功能一】多渠道批量（--channels）
#   【功能二】参数放行 7 项（messages.implicit / responses.* / chat.*）
#   【功能三】缓存写入功能矩阵（三协议 × {流式,非流式} × {5m,1h}），冷写 + 热读
# 报告：scripts/gen_pindu_cache_write_report.py 生成 HTML 报告
#
# 设计要点（与 run_pin_channel_job.sh 保持同构）：
#   1. 只依赖 Jenkins 内置 freestyle shell（无 pipeline / credentials-binding 插件）。
#   2. /workspace 为只读挂载，脚本与依赖先复制到 $WORKSPACE 再执行；
#      测试脚本按自身位置推导 ROOT，因此落在 $WORKSPACE 即输出到 $WORKSPACE/reports。
#   3. 凭据只从环境变量 / 容器内 env 文件读取，绝不落盘、绝不打印明文。
#   4. 缓存写入测试按「管理员 SK + -<渠道号> 后缀」定点渠道（NewAPI Token Pin）。
#   5. 退出码原样透传，供 Jenkins 判定构建结果。
# =============================================================================
set -uo pipefail

SRC_DIR="${SRC_DIR:-/workspace}"
WORK="${WORKSPACE:-$PWD}"

# ---- 构建参数（Jenkins 参数 -> 环境变量，允许 shell 直接调用时覆盖） ----
CHANNELS="${CHANNELS:-432}"                        # 渠道号，英文逗号分隔：432 或 421,424,432
MODEL="${MODEL:-${MODELS:-kimi-k3.1-pro}}"         # 被测模型；渠道 369 等需显式改（如 kimi-k3）
ONLY="${ONLY:-all}"                                # all=功能二+功能三 / mode=只测参数放行 / field=只测缓存字段
TTLS="${TTLS:-5m 1h}"                              # 缓存档位，空格分隔：5m / 1h / "5m 1h"
WAIT_1H="${WAIT_1H:-300}"                          # 1h 档写后等待秒数（须 > 5m 档有效期才有判别力）
WORKERS="${WORKERS:-24}"                           # 同时在途请求上限
REPEAT="${REPEAT:-1}"                              # 功能三每组合重复次数
GEN_HTML="${GEN_HTML:-true}"                       # 是否生成 HTML 报告
OUT_TAG="${OUT_TAG:-}"                             # 报告文件名附加标记（如 1h 专项），可留空
FAIL_ON_BAD="${FAIL_ON_BAD:-false}"                # true=出现 bad 级判定即构建失败
GATEWAY_URL="${GATEWAY_URL:-https://pinducloud.com.cn}"
DRY_RUN="${DRY_RUN:-false}"                        # true=只校验接线（资产/凭据/python），不发任何请求

OUT_DIR="${OUT_DIR:-$WORK/reports}"
SRC_SCRIPTS="${SRC_SCRIPTS:-$SRC_DIR/scripts}"
DST_SCRIPTS="$WORK/scripts"

# ---- 凭据注入：环境变量 > 构建参数 > 容器内 env 文件（按优先级回退） ----
# 当前 Jenkins 无 credentials-binding / env-inject 插件，凭据以「环境变量」为首选；
# 未注入时回退读取持久化卷内的 env 文件（与 PIN-Gate 系列共用同一个文件）。
ENV_FILE="${PIN_ENV_FILE:-/var/jenkins_home/pin_channel.env}"
if [ -f "$ENV_FILE" ]; then
  set -a
  # shellcheck disable=SC1090
  . "$ENV_FILE"
  set +a
fi

if [ -z "${NEWAPI_ADMIN_KEY:-}" ] && [ -n "${ADMIN_KEY:-}" ]; then
  export NEWAPI_ADMIN_KEY="$ADMIN_KEY"
fi
if [ -z "${NEWAPI_ADMIN_ACCESS_TOKEN:-}" ] && [ -n "${PAT:-}" ]; then
  export NEWAPI_ADMIN_ACCESS_TOKEN="$PAT"
fi

# 关键坑位：scripts/site_creds.py 的 cn 站点历史别名顺序里
# NEWAPI_ADMIN_ACCESS_TOKEN(PAT) 排在 NEWAPI_ADMIN_KEY(SK) 之前，
# 而本测试走 /v1/* 推理必须用 SK。故显式把 SK 落到最高优先级的
# PINDU_CN_TOKEN，避免 PAT 被当成推理 Key 导致 401。
if [ -z "${PINDU_CN_TOKEN:-}" ] && [ -n "${NEWAPI_ADMIN_KEY:-}" ]; then
  export PINDU_CN_TOKEN="$NEWAPI_ADMIN_KEY"
fi

# 渠道号归一：英文逗号 -> 空格（Jenkins 里习惯写 421,424,432）
CH_LIST="${CHANNELS//,/ }"
CH_LIST="$(echo "$CH_LIST" | tr -s ' ' | sed 's/^ //; s/ $//')"

echo "=========================================================================="
echo "🧪 Jenkins 缓存写入测试 (Cache-Write Gate)"
echo "📌 目标渠道 : ${CH_LIST:-(未指定)}"
echo "🧠 模型     : ${MODEL}"
echo "🧭 测试范围 : ${ONLY}   档位: ${TTLS}   1h 等待: ${WAIT_1H}s"
echo "⚡ 并发     : ${WORKERS}   重复: ${REPEAT}   门禁(bad即失败): ${FAIL_ON_BAD}"
echo "🌐 网关     : ${GATEWAY_URL}"
echo "📁 工作目录 : ${WORK}"
echo "🔑 推理SK   : $([ -n "${PINDU_CN_TOKEN:-${NEWAPI_ADMIN_KEY:-}}" ] && echo 已注入 || echo 缺失)"
echo "🔑 管理员PAT: $([ -n "${NEWAPI_ADMIN_ACCESS_TOKEN:-}" ] && echo 已注入 || echo 缺失-本测试非必需)"
echo "=========================================================================="

if [ -z "$CH_LIST" ]; then
  echo "[ERROR] 未指定目标渠道：请设置构建参数 CHANNELS（纯数字，多个用英文逗号分隔）。"
  exit 10
fi
case "$ONLY" in
  all|mode|field) : ;;
  *) echo "[ERROR] ONLY 只能取 all / mode / field，当前为 [$ONLY]。"; exit 11 ;;
esac
if [ -z "${PINDU_CN_TOKEN:-${NEWAPI_ADMIN_KEY:-}}" ]; then
  echo "[ERROR] 缺少推理用管理员 SK：请配置 Jenkins 环境变量 NEWAPI_ADMIN_KEY（sk- 开头）。"
  exit 2
fi

# ---- 准备可写工作区（/workspace 只读） ----
cd "$WORK" || exit 2
rm -rf "$DST_SCRIPTS"
mkdir -p "$DST_SCRIPTS" "$OUT_DIR"

for f in pindu_cache_write_test.py gen_pindu_cache_write_report.py site_creds.py cache_write_gate.py; do
  if [ -f "$SRC_SCRIPTS/$f" ]; then
    cp -f "$SRC_SCRIPTS/$f" "$DST_SCRIPTS/"
  else
    echo "[ERROR] 缺少测试资产 $SRC_SCRIPTS/$f"
    exit 3
  fi
done

# 网关可override：只改工作区副本，不动仓库源文件
if [ "$GATEWAY_URL" != "https://pinducloud.com.cn" ]; then
  if grep -q '^GATEWAY = ' "$DST_SCRIPTS/pindu_cache_write_test.py"; then
    sed -i "s|^GATEWAY = .*$|GATEWAY = \"${GATEWAY_URL}\"|" "$DST_SCRIPTS/pindu_cache_write_test.py"
    echo "[INFO] 网关已改为 $GATEWAY_URL（仅作用于本次构建副本）"
  else
    echo "[WARN] 未在测试脚本中找到 GATEWAY 常量，仍使用脚本内置网关。"
  fi
fi

# 输出 JSON 路径与渠道列表强绑定，显式指定避免与历史文件混淆
OUT_JSON="$OUT_DIR/_pindu_cache_write_$(echo "$CH_LIST" | tr ' ' '_').json"

# ---- 接线自检：不发任何请求，只验证资产/python/凭据与参数解析 ----
if [ "${DRY_RUN,,}" = "true" ]; then
  echo "🔍 DRY_RUN：只做接线自检，不发起任何推理请求（不消耗 Token）"
  if [ -n "$GATEWAY_URL" ]; then
    echo "   网关常量     : $(grep -m1 '^GATEWAY = ' "$DST_SCRIPTS/pindu_cache_write_test.py" || echo '(未找到)')"
  fi
  python3 -V || { echo "[ERROR] 容器内 python3 不可用"; exit 3; }
  python3 -m py_compile "$DST_SCRIPTS/pindu_cache_write_test.py" \
                        "$DST_SCRIPTS/gen_pindu_cache_write_report.py" \
                        "$DST_SCRIPTS/site_creds.py" \
                        "$DST_SCRIPTS/cache_write_gate.py" \
    && echo "   py_compile   : OK" || { echo "[ERROR] 测试脚本存在语法错误"; exit 3; }
  python3 -c 'import sys; sys.path.insert(0, sys.argv[1]); import site_creds; print("   site_creds   :", site_creds.describe("cn"))' "$DST_SCRIPTS"
  echo "   解析参数     : channels=[$CH_LIST] model=[$MODEL] only=[$ONLY] ttls=[$TTLS] wait1h=[$WAIT_1H] workers=[$WORKERS] repeat=[$REPEAT]"
  echo "   输出 JSON    : $OUT_JSON"
  echo "[DRY_RUN] 接线自检通过。"
  exit 0
fi

# ---- 执行缓存写入测试 ----
TTLS_ARGS=""
for t in $TTLS; do TTLS_ARGS="$TTLS_ARGS $t"; done

echo "▶ 执行: python3 scripts/pindu_cache_write_test.py --channels $CH_LIST --model $MODEL" \
     "--only $ONLY --ttls$TTLS_ARGS --wait-1h $WAIT_1H --workers $WORKERS --repeat $REPEAT"
# shellcheck disable=SC2086
python3 "$DST_SCRIPTS/pindu_cache_write_test.py" \
  --channels $CH_LIST \
  --model "$MODEL" \
  --only "$ONLY" \
  --ttls $TTLS_ARGS \
  --wait-1h "$WAIT_1H" \
  --workers "$WORKERS" \
  --repeat "$REPEAT" \
  --out "$OUT_JSON"
RC=$?

if [ ! -f "$OUT_JSON" ]; then
  echo "[ERROR] 未产出原始数据 $OUT_JSON（测试脚本退出码 $RC）"
  exit ${RC:-1}
fi

# ---- 生成 HTML 报告 ----
if [ "${GEN_HTML,,}" = "true" ]; then
  TAG_ARGS=""
  [ -n "${OUT_TAG// /}" ] && TAG_ARGS="--tag $OUT_TAG"
  echo "▶ 生成 HTML 报告: python3 scripts/gen_pindu_cache_write_report.py --src $OUT_JSON $TAG_ARGS"
  # shellcheck disable=SC2086
  python3 "$DST_SCRIPTS/gen_pindu_cache_write_report.py" --src "$OUT_JSON" $TAG_ARGS
  cp -f "$OUT_DIR"/*.html "$WORK/" 2>/dev/null || true
fi

# ---- 门禁判定（可选）：bad 级判定即失败 ----
if [ "${FAIL_ON_BAD,,}" = "true" ]; then
  python3 "$DST_SCRIPTS/cache_write_gate.py" --src "$OUT_JSON"
  GATE_RC=$?
  if [ "$GATE_RC" -ne 0 ]; then
    echo "[GATE] 存在缓存写入硬失败（退出码 $GATE_RC），构建判 FAILURE。"
    RC=$GATE_RC
  fi
fi

# ---- 回传报告到 Jenkins 工作区根，便于归档 ----
echo "---- 报告文件 ----"
cp -f "$OUT_DIR"/*.html "$WORK/" 2>/dev/null || true
cp -f "$OUT_DIR"/*.json "$WORK/" 2>/dev/null || true
ls -1 "$WORK"/*.html "$WORK"/*.json 2>/dev/null || true

echo "---- 构建退出码: $RC ----"
exit $RC
