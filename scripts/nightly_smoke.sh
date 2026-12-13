#!/usr/bin/env bash
# nightly 冒烟两步：真实应用进程启动（app）与真实沙箱链路（sandbox）。
#
# 为什么单独成脚本而不是把逻辑写进 .github/workflows/nightly.yml 的 run：
# 两步都要管后台进程（uvicorn / opensandbox-server）的起停、就绪轮询与失败日志，
# 且必须能在本机 docker 环境用同一条命令复现——workflow 里写两遍、本地再抄一份，
# 三处迟早漂移成「CI 里能跑、本地复现不了」。workflow 只调本脚本，各一步的
# 失败都让 job 红（没有 continue-on-error 的假绿）。
#
# 用法：
#   DATABASE_URL=postgresql+asyncpg://postgres:<pw>@127.0.0.1:<pgport>/postgres \
#   REDIS_URL=redis://127.0.0.1:<redisport>/15 \
#     bash scripts/nightly_smoke.sh app
#   bash scripts/nightly_smoke.sh sandbox
#
# app 模式的环境变量：
#   DATABASE_URL        必填，必须指向一次性 Postgres（nightly service 或本地
#                       `docker run postgres:17-alpine` 的临时库）；脚本不给默认值，
#                       免得误指到开发库。REDIS_URL 缺省 redis://127.0.0.1:6379/15
#                       （与 nightly job env 同口径）。
#   NIGHTLY_SMOKE_PORT  uvicorn 端口，缺省 8000。
#
# sandbox 模式的环境变量：
#   SANDBOX_SMOKE_PORT  opensandbox-server 端口，缺省 8080；本机该端口被已有
#                       dev server 占用时可改到别的空闲端口（脚本会改写一份临时
#                       配置的 [server].port，不动仓库里的 docker/opensandbox.toml）。
#
# 覆盖边界（写在这里，不要在 workflow/文档里另说一套）：
#   - app：真 uvicorn 进程 + 启动期 init.sql/迁移/schema guard（lifespan）+
#     /health/ready + 种子管理员表单登录 + /api/auth/me。不测聊天/SSE/S3。
#   - sandbox：docker build 沙箱镜像（构建失败即红）+ 本地 Docker 运行时的
#     opensandbox-server + scripts/smoke_sandbox.py 真建机全流程。不测 S3 产物
#     导出（脚本内显式置空 S3_ENDPOINT_URL，产物导出会打印跳过）、不测生产
#     K8s/Firecracker 运行时。

set -euo pipefail

cd "$(dirname "$0")/.."

APP_PID=""
SERVER_PID=""
WORK_DIR=""

port_free_or_fail() {
  # $1 = 端口，$2 = 模式名（报错文案用）。端口先验：被占就早停并点名，不让轮询
  # 误连到别的进程（本机 dev 的 uvicorn / opensandbox-server 常驻默认端口时尤其
  # 如此——轮询到不属于本脚本的服务上拿到 200，与「测错对象假绿」没有区别，
  # 实测踩到过：8000 上是另一进程时，/health/ready 照样 200）。
  if ! python3 - "$1" <<'PY'
import socket, sys
sock = socket.socket()
try:
    sock.bind(("127.0.0.1", int(sys.argv[1])))
except OSError:
    sys.exit(1)
finally:
    sock.close()
PY
  then
    echo "nightly_smoke $2: 127.0.0.1:$1 已被占用；换一个空闲端口（app: NIGHTLY_SMOKE_PORT=<端口>，sandbox: SANDBOX_SMOKE_PORT=<端口>）" >&2
    return 1
  fi
}

cleanup_app() {
  if [ -n "$APP_PID" ]; then
    kill "$APP_PID" 2>/dev/null || true
    wait "$APP_PID" 2>/dev/null || true
  fi
  [ -n "$WORK_DIR" ] && rm -rf "$WORK_DIR"
}

cleanup_sandbox() {
  if [ -n "$SERVER_PID" ]; then
    kill "$SERVER_PID" 2>/dev/null || true
    wait "$SERVER_PID" 2>/dev/null || true
  fi
  # 冒烟正常路径由 smoke_sandbox.py 自己 destroy、server 自己清 egress 容器；
  # 这里只兜「半路失败留下的沙箱容器」：删本次窗口内新建、且镜像属于沙箱侧的
  # 容器（bennett-sandbox:* / opensandbox/*）。快照之外新建的 buildkit builder
  # 等非沙箱容器不碰。
  if [ -f "$WORK_DIR/before_containers" ]; then
    docker ps -aq >"$WORK_DIR/after_containers" 2>/dev/null || true
    for id in $(comm -13 <(sort "$WORK_DIR/before_containers") <(sort "$WORK_DIR/after_containers")); do
      img=$(docker inspect -f '{{.Config.Image}}' "$id" 2>/dev/null || true)
      case "$img" in
        bennett-sandbox:*|opensandbox/*) docker rm -f "$id" >/dev/null 2>&1 || true ;;
        *) echo "nightly_smoke sandbox: 保留窗口内新建的非沙箱容器 $id（$img）" ;;
      esac
    done
  fi
  if [ -f "$WORK_DIR/before_networks" ]; then
    docker network ls -q >"$WORK_DIR/after_networks" 2>/dev/null || true
    for id in $(comm -13 <(sort "$WORK_DIR/before_networks") <(sort "$WORK_DIR/after_networks")); do
      name=$(docker network inspect -f '{{.Name}}' "$id" 2>/dev/null || true)
      case "$name" in
        *sandbox*|*egress*) docker network rm "$id" >/dev/null 2>&1 || true ;;
        *) echo "nightly_smoke sandbox: 保留窗口内新建的非沙箱网络 $id（$name）" ;;
      esac
    done
  fi
  [ -n "$WORK_DIR" ] && rm -rf "$WORK_DIR"
}

app_smoke() {
  local port="${NIGHTLY_SMOKE_PORT:-8000}"
  local base="http://127.0.0.1:${port}"
  : "${DATABASE_URL:?app 冒烟需要 DATABASE_URL 指向一次性 Postgres（见脚本头注释）}"
  export DATABASE_URL
  export REDIS_URL="${REDIS_URL:-redis://127.0.0.1:6379/15}"
  # 一次性回环环境的三项刻意设置：
  # - APP_ENV=development：sql/init.sql 的种子管理员 INSERT 只在非 production/staging
  #   时执行（生产闸门），production 下登录必然失败、测不到登录链路；
  # - AUTH_COOKIE_SECURE=false：回环明文 http 下 Secure cookie 不会被回传，/me 会 401；
  # - NO_PROXY 补 127.0.0.1：开发机/部分 runner 有 HTTP(S)_PROXY，探针与登录不能被送去代理。
  export APP_ENV=development
  export AUTH_COOKIE_SECURE=false
  export NO_PROXY="${NO_PROXY:+${NO_PROXY},}127.0.0.1,localhost"
  export no_proxy="${no_proxy:+${no_proxy},}127.0.0.1,localhost"

  port_free_or_fail "$port" app

  WORK_DIR=$(mktemp -d)
  trap cleanup_app EXIT

  uv run uvicorn app.server:app --host 127.0.0.1 --port "$port" >"$WORK_DIR/app.log" 2>&1 &
  APP_PID=$!

  local ready=0 code
  for _ in $(seq 1 60); do
    if ! kill -0 "$APP_PID" 2>/dev/null; then
      echo "nightly_smoke app: uvicorn 提前退出，日志尾部：" >&2
      tail -50 "$WORK_DIR/app.log" >&2 || true
      return 1
    fi
    code=$(curl -sS -m 3 -o "$WORK_DIR/ready.json" -w '%{http_code}' "$base/health/ready" 2>/dev/null || true)
    if [ "$code" = "200" ]; then
      ready=1
      break
    fi
    sleep 2
  done
  if [ "$ready" != "1" ]; then
    echo "nightly_smoke app: /health/ready 在 120s 内未返回 200，日志尾部：" >&2
    tail -50 "$WORK_DIR/app.log" >&2 || true
    return 1
  fi
  echo "nightly_smoke app: /health/ready -> $(cat "$WORK_DIR/ready.json")"

  # 登录是 OAuth2 密码流的表单编码（username/password），发 JSON 会 422；
  # 种子口令 bennett-dev-2026 是 sql/init.sql 注释里的仓库公开开发口令，
  # 只对这个一次性 service 库生效——生产环境 init.sql 的闸门不会插入该账号。
  code=$(curl -sS -m 10 -c "$WORK_DIR/cookies" -o /dev/null -w '%{http_code}' \
    --data-urlencode 'username=admin@example.com' \
    --data-urlencode 'password=bennett-dev-2026' \
    "$base/api/auth/login")
  if [ "$code" != "204" ]; then
    echo "nightly_smoke app: POST /api/auth/login 返回 $code（期望 204），日志尾部：" >&2
    tail -50 "$WORK_DIR/app.log" >&2 || true
    return 1
  fi

  local me
  me=$(curl -sS -m 10 -b "$WORK_DIR/cookies" "$base/api/auth/me")
  case "$me" in
    *'"email":"admin@example.com"'*) ;;
    *)
      echo "nightly_smoke app: GET /api/auth/me 响应异常：$me" >&2
      return 1
      ;;
  esac
  echo "nightly_smoke app: 登录 204 + /api/auth/me -> $me"
  echo "nightly_smoke app: OK"
}

sandbox_smoke() {
  local port="${SANDBOX_SMOKE_PORT:-8080}"
  WORK_DIR=$(mktemp -d)
  trap cleanup_sandbox EXIT

  export NO_PROXY="${NO_PROXY:+${NO_PROXY},}127.0.0.1,localhost"
  export no_proxy="${no_proxy:+${no_proxy},}127.0.0.1,localhost"

  # 端口先验（本机 dev server 常驻 8080 时尤其如此——连错 server 的「绿」比红更糟）。
  port_free_or_fail "$port" sandbox

  # 沙箱镜像在本步构建：构建失败即该步红（不跳过、不降级）。
  # server 建机时直接用这个 tag（scripts/smoke_sandbox.py 与 .env.example 的
  # SANDBOX_TEMPLATE_VERSION=0.1 同源）。
  docker build -f docker/sandbox.Dockerfile -t bennett-sandbox:0.1 .

  docker ps -aq >"$WORK_DIR/before_containers" 2>/dev/null || true
  docker network ls -q >"$WORK_DIR/before_networks" 2>/dev/null || true

  # 临时配置：只把 [server].port 改到目标端口，其余与仓库 docker/opensandbox.toml
  # 逐字一致；改不到就宁可红也不猜。
  python3 - "$port" "$WORK_DIR/opensandbox.toml" <<'PY'
import re, sys
from pathlib import Path
port, out = sys.argv[1], Path(sys.argv[2])
src = Path("docker/opensandbox.toml").read_text(encoding="utf-8")
new, count = re.subn(r"^port\s*=\s*8080\s*$", f"port = {port}", src, count=1, flags=re.M)
if count != 1:
    sys.exit("nightly_smoke sandbox: docker/opensandbox.toml 里找不到 `port = 8080`，改写失败")
out.write_text(new, encoding="utf-8")
PY

  # server 用隔离 HOME 起：docker/opensandbox.toml 的 sqlite store 落在
  # ~/.opensandbox/ 下，隔离空 HOME 保证每跑必是干净状态、也不与本机 dev
  # server 的库抢同一把写锁；uvx 缓存仍复用既有 UV_CACHE_DIR（或 ~/.cache/uv），
  # 不在隔离 HOME 里重下 61 个包。
  mkdir -p "$WORK_DIR/home"
  local uv_cache="${UV_CACHE_DIR:-$HOME/.cache/uv}"
  HOME="$WORK_DIR/home" \
  UV_CACHE_DIR="$uv_cache" \
  OPENSANDBOX_INSECURE_SERVER=YES \
    uvx opensandbox-server --config "$WORK_DIR/opensandbox.toml" >"$WORK_DIR/server.log" 2>&1 &
  SERVER_PID=$!

  local ready=0
  for _ in $(seq 1 60); do
    if ! kill -0 "$SERVER_PID" 2>/dev/null; then
      echo "nightly_smoke sandbox: opensandbox-server 提前退出，日志尾部：" >&2
      tail -50 "$WORK_DIR/server.log" >&2 || true
      return 1
    fi
    if curl -fsS -m 3 "http://127.0.0.1:$port/health" >/dev/null 2>&1; then
      ready=1
      break
    fi
    sleep 2
  done
  if [ "$ready" != "1" ]; then
    echo "nightly_smoke sandbox: opensandbox-server /health 在 120s 内未就绪（127.0.0.1:$port），日志尾部：" >&2
    tail -50 "$WORK_DIR/server.log" >&2 || true
    return 1
  fi
  echo "nightly_smoke sandbox: opensandbox-server ready on 127.0.0.1:$port"

  # S3_ENDPOINT_URL 置空是刻意的覆盖边界：产物导出走对象存储不在本步射程内，
  # smoke_sandbox.py 测不到时会明确打印跳过，而不是连到某个开发机 .env 的桶。
  if ! S3_ENDPOINT_URL='' SANDBOX_SERVER_URL="http://127.0.0.1:$port" \
    uv run python scripts/smoke_sandbox.py; then
    echo "nightly_smoke sandbox: smoke_sandbox.py 失败，server 日志尾部：" >&2
    tail -50 "$WORK_DIR/server.log" >&2 || true
    return 1
  fi
  echo "nightly_smoke sandbox: OK"
}

case "${1:-}" in
  app) app_smoke ;;
  sandbox) sandbox_smoke ;;
  *)
    echo "usage: bash scripts/nightly_smoke.sh <app|sandbox>" >&2
    exit 2
    ;;
esac
