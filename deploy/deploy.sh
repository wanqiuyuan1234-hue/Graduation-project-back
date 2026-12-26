#!/usr/bin/env bash
# 后端发布脚本：由 GitHub Actions 通过 SSH 执行（不手动运行也可）
# 用法：IMAGE_TAG=<git sha> bash deploy.sh
#
# 设计原则：任何一步失败都必须让 CD 变红，不能用 || true 吞掉关键错误。
#
# 【重要约束】本脚本在 CI 里是通过
#   ssh ... "IMAGE_TAG=<sha> bash -s" < deploy/deploy.sh
# 从 stdin 喂给远端 bash 的，也就是"脚本文本本身"就是 bash 的 stdin。
# 因此脚本内任何子进程读 stdin，都会把还没被 bash 解析的脚本文本读走，
# bash 随后读到 EOF 就直接以 0 退出 —— 表现就是"CI 绿色但服务器没更新"。
# 所以：所有可能读 stdin 的命令（docker compose run / rm 等）必须显式加
# `-T` 或 `</dev/null`，新增命令也要遵守这条。
set -euo pipefail

: "${IMAGE_TAG:?缺少 IMAGE_TAG（应为 git sha）}"
APP_DIR="${APP_DIR:-/opt/coderag}"
cd "$APP_DIR"

# 本次部署开始的时刻（UTC 秒）：用于事后校验 backend 容器确实是本次启动的
DEPLOY_STARTED_EPOCH="$(date -u +%s)"
# 只有完整执行到脚本最后一行的 "成功路径" 才会置 1；
# on_exit 用它来识别"脚本被 stdin EOF 截断却以 0 退出"的假成功。
DEPLOY_COMPLETED=0

say() { echo "[deploy] $*"; }

dump_diagnostics() {
  echo "---------------- 诊断信息 ----------------"
  docker compose ps -a </dev/null || true
  echo "--- 80 端口监听 ---"
  (ss -lntp 2>/dev/null || netstat -lntp 2>/dev/null) | grep ':80 ' || echo "(80 未监听)"
  echo "--- nginx 端口映射 ---"
  nginx_id="$(docker compose ps -q nginx </dev/null 2>/dev/null || true)"
  if [ -n "$nginx_id" ]; then docker port "$nginx_id" || true; fi
  echo "--- backend 容器镜像/启动时间 ---"
  backend_id="$(docker compose ps -q backend </dev/null 2>/dev/null || true)"
  if [ -n "$backend_id" ]; then
    docker inspect -f 'Image={{.Config.Image}} ImageID={{.Image}} StartedAt={{.State.StartedAt}} Status={{.State.Status}}' "$backend_id" || true
  else
    echo "(backend 容器不存在)"
  fi
  echo "--- backend 最近日志 ---"
  docker compose logs --tail=80 backend </dev/null || true
  echo "--- 期望 tag ---"
  echo "IMAGE_TAG=${IMAGE_TAG}"
  echo "-----------------------------------------"
}

fail() {
  echo "部署失败：$*" >&2
  exit 1
}

# 统一出口：失败即输出诊断；"没跑到结尾"也判定为失败（防止假绿）
on_exit() {
  rc=$?
  trap - EXIT
  if [ "$rc" -ne 0 ]; then
    echo "部署失败（退出码 $rc），输出诊断信息：" >&2
    dump_diagnostics || true
  elif [ "$DEPLOY_COMPLETED" -ne 1 ]; then
    echo "错误：脚本没有执行到结尾就退出了（退出码 0）。" >&2
    echo "这通常意味着某个子进程读走了 stdin 里的剩余脚本文本，bash 提前遇到 EOF。" >&2
    dump_diagnostics || true
    rc=1
  fi
  exit "$rc"
}
trap on_exit EXIT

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
# .env 写错会让后面整条链路都用错镜像，这里先卡住
grep -qx "BACKEND_TAG=${IMAGE_TAG}" .env \
  || fail ".env 中的 BACKEND_TAG 未写成 ${IMAGE_TAG}（检查 .env 是否可写）"

# 2. 拉取新镜像（只拉后端，避免动到前端）
docker compose pull backend </dev/null

# 3. 数据库必须先就绪（不能只 up，要等到 healthy，否则迁移会偶发连接失败）
docker compose up -d pg </dev/null
say "等待 pg 健康..."
for i in $(seq 1 30); do
  pg_id="$(docker compose ps -q pg </dev/null)"
  pg_status="$(docker inspect -f '{{if .State.Health}}{{.State.Health.Status}}{{else}}{{.State.Status}}{{end}}' "$pg_id" 2>/dev/null || echo unknown)"
  [ "$pg_status" = "healthy" ] && break
  [ "$i" = "30" ] && fail "pg 60 秒内未就绪（状态：$pg_status）"
  sleep 2
done

# 4. 迁移（幂等：migrate_ingest 内部 create_all(checkfirst) + CREATE ... IF NOT EXISTS）
# 注意：`docker compose run` 默认是交互式的（分配 TTY 并 attach stdin），
# 会把 stdin 里剩余的脚本文本读走，导致本脚本提前 EOF 并以 0 退出。
# 所以这里必须同时加 `-T`（不分配 TTY）和 `</dev/null`（彻底断掉 stdin）。
docker compose run --rm -T backend python scripts/migrate_ingest.py < /dev/null
docker compose run --rm -T backend python scripts/migrate_chat.py < /dev/null

# 5. 强制重建后端容器。
#    仅靠 `up -d` 在"容器已存在且镜像 tag 字符串未变"等情况下可能不会重建，
#    会出现"CI 成功但跑的还是旧容器"；--force-recreate 保证用本次 IMAGE_TAG 重新拉起。
say "强制重建 backend（期望 tag=${IMAGE_TAG}）..."
docker compose up -d --no-deps --force-recreate backend </dev/null

# 5.1 校验实际运行的镜像就是本次构建的 tag，避免"部署成功但跑的还是旧镜像"
backend_id="$(docker compose ps -q backend </dev/null)"
[ -n "$backend_id" ] || fail "backend 容器不存在（docker compose ps -q backend 为空）"

actual_image="$(docker inspect -f '{{.Config.Image}}' "$backend_id" 2>/dev/null || true)"
[ -n "$actual_image" ] || fail "无法读取 backend 容器的镜像引用（容器可能未正常创建）"
case "$actual_image" in
  *":$IMAGE_TAG") ;;
  *) fail "backend 运行镜像与期望不一致：期望 tag=$IMAGE_TAG，实际=$actual_image" ;;
esac

# 5.2 校验容器真实运行的镜像 ID 与宿主机上该 tag 解析出的镜像 ID 一致。
#     只比 tag 字符串不够：tag 存在但容器仍指向旧镜像 ID 时，字符串校验会误判通过。
running_image_id="$(docker inspect -f '{{.Image}}' "$backend_id")"
expected_image_id="$(docker image inspect -f '{{.Id}}' "$actual_image" 2>/dev/null || true)"
[ -n "$expected_image_id" ] || fail "宿主机上找不到 ${actual_image} 对应的镜像（pull 是否失败？）"
[ "$running_image_id" = "$expected_image_id" ] \
  || fail "backend 容器运行的镜像 ID ($running_image_id) 与 ${actual_image} 的镜像 ID ($expected_image_id) 不一致（容器仍是旧镜像）"

# 5.3 校验容器是"本次部署"启动的：StartedAt 必须晚于脚本开始执行的时间
started_at="$(docker inspect -f '{{.State.StartedAt}}' "$backend_id")"
started_epoch="$(date -u -d "$started_at" +%s 2>/dev/null || true)"
if [ -n "$started_epoch" ]; then
  [ "$started_epoch" -ge "$DEPLOY_STARTED_EPOCH" ] \
    || fail "backend 容器启动时间 $started_at 早于本次部署开始时间，说明后端并未被真正重启"
else
  echo "[deploy] 警告：无法解析容器启动时间（$started_at），跳过启动时间校验"
fi

# 5.4 等待后端健康检查通过（镜像 Dockerfile 内已定义 HEALTHCHECK）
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
#    这里不加 -T（rm 不是 run 子命令，无此参数），改用它自己的 -f 免交互 + </dev/null 防读 stdin。
docker compose rm -sf nginx < /dev/null || fail "删除旧 nginx 容器失败"

# 6.1 端口 80 必须空闲；被其他容器占用时直接失败，不再静默跳过
if (ss -lntp 2>/dev/null || netstat -lntp 2>/dev/null) | grep -q ':80 '; then
  echo "错误：80 端口仍被占用，nginx 无法绑定：" >&2
  (ss -lntp 2>/dev/null || netstat -lntp 2>/dev/null) | grep ':80 ' || true
  docker ps --filter publish=80 --format 'table {{.Names}}\t{{.Image}}\t{{.Ports}}\t{{.Status}}' || true
  echo "请先停掉占用 80 的容器（例如旧栈：docker stop nginx frontend），再重新部署。" >&2
  exit 1
fi

docker compose up -d --no-deps nginx </dev/null
nginx_id="$(docker compose ps -q nginx </dev/null)"
[ -n "$nginx_id" ] || fail "nginx 容器不存在（docker compose ps -q nginx 为空）"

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

# 8. 收尾复核：nginx 重建后 backend 仍必须是本次镜像且健康
backend_id="$(docker compose ps -q backend </dev/null)"
[ -n "$backend_id" ] || fail "收尾复核：backend 容器不存在"
final_image="$(docker inspect -f '{{.Config.Image}}' "$backend_id" 2>/dev/null || true)"
case "$final_image" in
  *":$IMAGE_TAG") ;;
  *) fail "收尾复核：backend 镜像已不是本次 tag，期望 tag=$IMAGE_TAG，实际=$final_image" ;;
esac
final_health="$(docker inspect -f '{{if .State.Health}}{{.State.Health.Status}}{{else}}{{.State.Status}}{{end}}' "$backend_id" 2>/dev/null || echo unknown)"
[ "$final_health" = "healthy" ] || fail "收尾复核：backend 状态为 $final_health，不是 healthy"

say "部署完成：后端健康、nginx 已监听 80、首页与 /api 校验通过（tag=${IMAGE_TAG}）"
# 必须是最后一条语句：只有真正跑到这里，on_exit 才认定部署成功
DEPLOY_COMPLETED=1
