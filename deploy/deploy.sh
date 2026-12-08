#!/usr/bin/env bash
# 后端发布脚本：由 GitHub Actions 通过 SSH 执行（不手动运行也可）
# 用法：IMAGE_TAG=<git sha> bash deploy.sh
#
# 设计原则：任何一步失败都必须让 CD 变红，不能用 || true 吞掉关键错误。
set -euo pipefail

: "${IMAGE_TAG:?缺少 IMAGE_TAG（应为 git sha）}"
APP_DIR="${APP_DIR:-/opt/coderag}"
cd "$APP_DIR"

say() { echo "[deploy] $*"; }

dump_diagnostics() {
  echo "---------------- 诊断信息 ----------------"
  docker compose ps -a || true
  echo "--- 80 端口监听 ---"
  (ss -lntp 2>/dev/null || netstat -lntp 2>/dev/null) | grep ':80 ' || echo "(80 未监听)"
  echo "--- nginx 端口映射 ---"
  nginx_id="$(docker compose ps -q nginx 2>/dev/null || true)"
  if [ -n "$nginx_id" ]; then docker port "$nginx_id" || true; fi
  echo "--- backend 最近日志 ---"
  docker compose logs --tail=80 backend || true
  echo "-----------------------------------------"
}

fail() {
  echo "部署失败：$*" >&2
  dump_diagnostics
  exit 1
}

# 0. 数据目录必须由容器用户（uid 10001）可写，否则 Chroma/克隆会失败
for dir in data/chroma data/repos; do
  if ! owner="$(stat -c '%u' "$dir" 2>/dev/null)"; then
    echo "权限错误：当前用户 $(id -un) 无法读取 $dir（缺少目录遍历权限）。"
    echo "请在服务器执行：sudo chown -R 10001:10001 $APP_DIR/data && sudo chmod 755 $APP_DIR/data $APP_DIR/data/*"
    exit 1
  fi
  if [ "$owner" != "10001" ]; then
    echo "权限错误：$dir 属主是 $owner，应为 10001。请执行：sudo chown -R 10001:10001 $APP_DIR/data"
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

# 3. 数据库必须先就绪（不能只 up，要等到 healthy，否则迁移会偶发连接失败）
docker compose up -d pg
say "等待 pg 健康..."
for i in $(seq 1 30); do
  pg_id="$(docker compose ps -q pg)"
  pg_status="$(docker inspect -f '{{if .State.Health}}{{.State.Health.Status}}{{else}}{{.State.Status}}{{end}}' "$pg_id" 2>/dev/null || echo unknown)"
  [ "$pg_status" = "healthy" ] && break
  [ "$i" = "30" ] && fail "pg 60 秒内未就绪（状态：$pg_status）"
  sleep 2
done

# 4. 迁移（幂等：migrate_ingest 内部 create_all(checkfirst) + CREATE ... IF NOT EXISTS）
docker compose run --rm backend python scripts/migrate_ingest.py
docker compose run --rm backend python scripts/migrate_chat.py

# 5. 重建后端容器（镜像 tag 变化时 compose 会自动重建）
docker compose up -d --no-deps backend

# 5.1 校验实际运行的镜像就是本次构建的 tag，避免"部署成功但跑的还是旧镜像"
backend_id="$(docker compose ps -q backend)"
actual_image="$(docker inspect -f '{{.Config.Image}}' "$backend_id")"
case "$actual_image" in
  *":$IMAGE_TAG") ;;
  *) fail "backend 运行镜像与期望不一致：期望 tag=$IMAGE_TAG，实际=$actual_image" ;;
esac

# 5.2 等待后端健康检查通过（镜像 Dockerfile 内已定义 HEALTHCHECK）
say "等待 backend 健康..."
for i in $(seq 1 120); do
  backend_status="$(docker inspect -f '{{if .State.Health}}{{.State.Health.Status}}{{else}}{{.State.Status}}{{end}}' "$backend_id" 2>/dev/null || echo unknown)"
  [ "$backend_status" = "healthy" ] && break
  [ "$i" = "120" ] && fail "backend 240 秒内未通过健康检查（状态：$backend_status）"
  sleep 2
done

# 6. 每次都删除并重建 nginx 容器。
#    端口冲突时 Docker 可能留下 "Up 但 Networks/Ports 为空" 的残对象，
#    docker start / compose up 都不会修复它，只有删除重建才能恢复端口发布。
docker compose rm -sf nginx >/dev/null 2>&1 || true

# 6.1 端口 80 必须空闲；被其他容器占用时直接失败，不再静默跳过
if (ss -lntp 2>/dev/null || netstat -lntp 2>/dev/null) | grep -q ':80 '; then
  echo "错误：80 端口仍被占用，nginx 无法绑定：" >&2
  (ss -lntp 2>/dev/null || netstat -lntp 2>/dev/null) | grep ':80 ' || true
  docker ps --filter publish=80 --format 'table {{.Names}}\t{{.Image}}\t{{.Ports}}\t{{.Status}}' || true
  echo "请先停掉占用 80 的容器（例如旧栈：docker stop nginx frontend），再重新部署。" >&2
  exit 1
fi

docker compose up -d --no-deps nginx
nginx_id="$(docker compose ps -q nginx)"

# 6.2 校验端口确实发布到宿主机（防止"容器 Up 但 80 没映射"）
for i in $(seq 1 15); do
  if docker port "$nginx_id" 2>/dev/null | grep -q '^80/tcp -> 0.0.0.0:80$'; then
    break
  fi
  [ "$i" = "15" ] && fail "nginx 已启动但 80 端口未发布（docker port 输出为空，检查宿主机 80 占用）"
  sleep 1
done

# 7. 端到端硬校验：必须经过 nginx 访问，失败即非 0 退出，让 CD 变红
say "校验站点可用性..."
for i in $(seq 1 30); do
  if curl -fsS --max-time 5 http://127.0.0.1/api/chat/config >/dev/null 2>&1; then
    break
  fi
  [ "$i" = "30" ] && fail "经 nginx 访问 /api/chat/config 失败（站点不可用）"
  sleep 2
done

config_body="$(curl -fsS --max-time 5 http://127.0.0.1/api/chat/config)" \
  || fail "/api/chat/config 不可访问"
echo "$config_body" | grep -q '"llm_configured"' \
  || fail "/api/chat/config 返回内容异常（缺少 llm_configured）"
echo "$config_body" | grep -q '"llm_configured":true' \
  || echo "[deploy] 警告：llm_configured=false，对话会走兜底，请检查服务器 .env 的 LLM_API_KEY"

curl -fsS --max-time 5 -o /dev/null http://127.0.0.1/ \
  || fail "首页 http://127.0.0.1/ 不可访问"
curl -fsS --max-time 5 -o /dev/null http://127.0.0.1/api/repos \
  || fail "/api/repos 不可访问"

echo "部署完成：后端健康、nginx 已监听 80、首页与 /api 校验通过（tag=${IMAGE_TAG}）"
