#!/usr/bin/env bash
# 在 VPS 上执行：把 qywx-push-gateway 起成只监听 127.0.0.1 的容器，并自检
# 用法： sudo bash deploy/install-vps.sh [/opt/qywx-push-gateway]
set -euo pipefail

APP_DIR="${1:-/opt/qywx-push-gateway}"

if [[ $EUID -ne 0 ]]; then
  echo "请用 root 或 sudo 运行" >&2
  exit 1
fi

cd "$APP_DIR" || { echo "目录不存在：$APP_DIR" >&2; exit 1; }

if [[ ! -f .env ]]; then
  echo "缺少 $APP_DIR/.env —— 先执行：" >&2
  echo "  cp .env.example .env && vi .env   # 填入 QYWX_SECRET_KEY / CORPID / AGENTID / SECRET" >&2
  exit 1
fi

if ! command -v docker >/dev/null 2>&1; then
  echo "未检测到 docker，请先安装 docker-ce 与 compose 插件后再运行本脚本" >&2
  exit 1
fi
if ! docker compose version >/dev/null 2>&1; then
  echo "未检测到 docker compose 插件（docker-compose-plugin）" >&2
  exit 1
fi

echo "==> 构建并启动（端口仅绑 127.0.0.1:5105）"
docker compose -f docker-compose.vps.yml up -d --build

echo "==> 等待健康检查"
for i in $(seq 1 20); do
  if curl -fsS --max-time 2 http://127.0.0.1:5105/healthz >/tmp/qywx_health.json 2>/dev/null; then
    cat /tmp/qywx_health.json; echo
    break
  fi
  sleep 1
  [[ $i -eq 20 ]] && { echo "健康检查失败，查看日志： docker compose -f docker-compose.vps.yml logs --tail=80"; exit 1; }
done

echo
echo "==> 本机出口 IP（若尚未加入企业微信「企业可信IP」，请添加）"
curl -fsS --max-time 5 https://ifconfig.me || echo "(获取失败，可用 curl ipinfo.io/ip)"
echo

cat <<'TIP'

下一步：
1) 企业微信后台 → 应用管理 → 企业可信IP → 添加上面这个出口 IP
2) 上游 Webhook 发送方填：
   Webhook 地址： http://127.0.0.1:5105/webhook?num=1&toparty=<部门ID>&title=通知
   自定义请求头： Authorization: Bearer <QYWX_SECRET_KEY>
3) 先在地址末尾加 &dry=1 点「测试发送」，看到 rendered.content 后去掉 dry
TIP
