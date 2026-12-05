#!/usr/bin/env sh
# 测试分支图谱服务 · Linux 一键部署
#   sh install.sh                 # 安装到 /opt/ai-test-map，端口 8770
#   PORT=9000 APP_DIR=/srv/map sh install.sh
# 需要：root（写 systemd）、python3 >= 3.8（只用标准库）
set -eu

APP_DIR="${APP_DIR:-/opt/ai-test-map}"
PORT="${PORT:-8770}"
TOKEN="${TOKEN:-}"
SERVICE="ai-test-map"
SRC="$(cd "$(dirname "$0")/.." && pwd)"

say() { printf '\033[1;34m==>\033[0m %s\n' "$*"; }
die() { printf '\033[1;31mERROR\033[0m %s\n' "$*" >&2; exit 1; }

[ "$(id -u)" = "0" ] || die "请用 root 执行"
command -v python3 >/dev/null 2>&1 || die "缺少 python3"
python3 -c 'import sys; sys.exit(0 if sys.version_info >= (3,8) else 1)' || die "python3 版本需 >= 3.8"

say "安装目录：$APP_DIR"
mkdir -p "$APP_DIR"
cp "$SRC/serve.py" "$SRC/index.html" "$APP_DIR/"
chmod 644 "$APP_DIR"/*.py "$APP_DIR"/*.html

if [ ! -f /etc/ai-test-map.env ]; then
  say "生成 /etc/ai-test-map.env 模板（请填写后重启服务）"
  cat > /etc/ai-test-map.env <<'EOF'
# Jenkins 连接信息：建议用专用账号 + API Token（用户 → 设置 → API Token）
JENKINS_URL=https://jenkins.example.com
JENKINS_USER=your-user
JENKINS_API_TOKEN=your-api-token
# 页面访问口令，留空则不校验（不推荐）
MAP_TOKEN=
EOF
  chmod 600 /etc/ai-test-map.env
else
  say "凭据文件已存在，保持不动：/etc/ai-test-map.env"
fi

say "写 systemd 单元 /etc/systemd/system/${SERVICE}.service"
cat > "/etc/systemd/system/${SERVICE}.service" <<EOF
[Unit]
Description=AI test branch map (standalone service page)
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
User=$([ -n "${RUN_USER:-}" ] && echo "$RUN_USER" || echo root)
EnvironmentFile=/etc/ai-test-map.env
WorkingDirectory=${APP_DIR}
ExecStart=/usr/bin/env python3 ${APP_DIR}/serve.py --host 0.0.0.0 --port ${PORT}
Restart=always
RestartSec=3
NoNewPrivileges=true
PrivateTmp=true

[Install]
WantedBy=multi-user.target
EOF

systemctl daemon-reload
systemctl enable --now "$SERVICE" >/dev/null
sleep 2

say "健康检查"
if curl -fsS "http://127.0.0.1:${PORT}/api/health" >/dev/null; then
  echo "  OK  http://127.0.0.1:${PORT}/"
else
  echo "  失败，查看：journalctl -u ${SERVICE} -n 50 --no-pager"
  exit 1
fi

if command -v firewall-cmd >/dev/null 2>&1; then
  say "放行 firewalld 端口 ${PORT}"
  firewall-cmd --permanent --add-port="${PORT}/tcp" >/dev/null && firewall-cmd --reload >/dev/null
elif command -v ufw >/dev/null 2>&1; then
  say "放行 ufw 端口 ${PORT}"
  ufw allow "${PORT}/tcp" >/dev/null 2>&1 || true
fi

cat <<EOF

完成。下一步：
  1) 编辑 /etc/ai-test-map.env 填 Jenkins 账号与 Token，然后 systemctl restart ${SERVICE}
  2) 访问 http://<服务器IP>:${PORT}/$([ -n "$TOKEN" ] && echo "?t=${TOKEN}")
  3) 想挂到 Jenkins 域名下，在反代加：
       location /ai-test/ { proxy_pass http://127.0.0.1:${PORT}/; proxy_set_header Host \$host; }
EOF
