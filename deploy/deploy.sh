#!/usr/bin/env bash
# 后端发布脚本：由 GitHub Actions 通过 SSH 执行（不手动运行也可）
# 用法：IMAGE_TAG=<git sha> bash deploy.sh
set -euo pipefail

: "${IMAGE_TAG:?缺少 IMAGE_TAG（应为 git sha）}"
APP_DIR="${APP_DIR:-/opt/coderag}"
cd "$APP_DIR"

# 0. 数据目录必须由容器用户（uid 10001）可写，否则 Chroma/克隆会失败
for dir in data/chroma data/repos; do
  if [ "$(stat -c '%u' "$dir")" != "10001" ]; then
    echo "权限错误：$dir 属主不是 10001。请先执行：sudo chown -R 10001:10001 $APP_DIR/data"
    exit 1
  fi
done

# 1. 记录要运行的镜像版本（compose 自动读取同目录 .env）
if grep -q '^BACKEND_TAG=' .env; then
  sed -i "s|^BACKEND_TAG=.*|BACKEND_TAG=${IMAGE_TAG}|" .env
else
  printf '\nBACKEND_TAG=%s\n' "$IMAGE_TAG" >> .env
fi

# 2. 拉取新镜像（只拉后端，避免动到前端）
docker compose pull backend

# 3. 数据库必须先就绪
docker compose up -d pg

# 4. 迁移（幂等：create checkfirst / CREATE ... IF NOT EXISTS）
docker compose run --rm backend python scripts/migrate_ingest.py
docker compose run --rm backend python scripts/migrate_chat.py

# 5. 重建后端容器
docker compose up -d --no-deps backend

# 6. 让 nginx 重新解析 upstream（容器 IP 会变化）；首次部署时 nginx/前端镜像可能还不存在
docker compose up -d --no-deps nginx || true
docker compose exec -T nginx nginx -s reload || true

# 7. 冒烟检查：直接查容器内 8000 端口，不依赖 nginx 是否已启动
for i in $(seq 1 30); do
  if docker compose exec -T backend python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/', timeout=3)" >/dev/null 2>&1; then
    echo "部署完成：后端健康检查通过（tag=${IMAGE_TAG}）"
    exit 0
  fi
  if [ "$i" -eq 30 ]; then
    echo "部署失败：后端 2 分钟内未通过健康检查"
    docker compose logs --tail=80 backend
    exit 1
  fi
  sleep 4
done
