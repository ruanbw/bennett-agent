#!/usr/bin/env bash
# 生成 docker-compose.secrets.yml 需要的密钥文件（secrets/ 目录，权限 600）。
#
# 为什么要有这个脚本：密钥从「.env 里的一行」变成「一个文件」之后，手工创建很容易
# 漏项或写错文件名；而**漏项的表现不是报错**，是 compose 在 `up` 时说
# "secret xxx: file not found"，或者更糟——文件存在但名字拼错，于是那一项静默不生效
# （`Settings` 找不到同名文件就去读环境变量，而环境变量已被叠加文件置空）。
# 把「文件清单 + 权限 + 互相一致的口令」收进一个脚本，才有唯一正确的做法。
#
# 用法：
#   bash scripts/setup_secrets.sh            # 只补缺失的文件，已有的不动
#   bash scripts/setup_secrets.sh --force    # 全部重新生成（CI 用；会破坏现有部署的会话与库口令）
#
# 不覆盖已有文件是默认行为：`auth_secret` 一换，库里已加密的提供商 API Key 就解不开
# （见 docs/guide/configuration.md）。「重跑一次脚本」不该造成这种后果。
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
SECRETS_DIR="$ROOT/secrets"
COMPOSE_FILE="$ROOT/docker-compose.secrets.yml"
ENV_FILE="$ROOT/.env"

force=0
[ "${1:-}" = "--force" ] && force=1

rand() {
  # token_urlsafe(48) = 64 字符，远超 AUTH_SECRET 要求的 32 字符下限。
  # 不用 `openssl rand -base64`：不同平台的换行/填充行为不一致，而 DSN 里出现换行
  # 会让连接串在括号/引号上莫名失败。
  python3 -c 'import secrets; print(secrets.token_urlsafe(48))'
}

# 从 .env 取一个键的值（只在存在时用），避免与那里已有的配置打架
env_value() {
  [ -f "$ENV_FILE" ] || return 0
  sed -n "s/^[[:space:]]*$1=//p" "$ENV_FILE" | tail -n 1
}

mkdir -p "$SECRETS_DIR"
chmod 700 "$SECRETS_DIR"

# 文件清单**从叠加文件里读**，不在这里再抄一份：抄一份就一定会在新增密钥后漂移，
# 而漂移的症状是「某一项没生成 → compose 起不来」，却看不出是脚本过期了。
# 不用 mapfile：stock macOS 的 /bin/bash 还是 3.2，没有这个内建（会 command not found）。
# 用 while-read 读进程替换——写成管道的话 while 在子 shell 里，数组赋完就丢了。
SECRET_FILES=()
while IFS= read -r name; do
  [ -n "$name" ] || continue
  SECRET_FILES+=("$name")
done < <(sed -n 's|^[[:space:]]*file:[[:space:]]*\./secrets/\([^[:space:]]*\).*|\1|p' "$COMPOSE_FILE")
if [ "${#SECRET_FILES[@]}" -eq 0 ]; then
  echo "错误：没能从 $COMPOSE_FILE 解析出任何 secret 文件路径。" >&2
  exit 1
fi

# 生成顺序**不是**叠加文件里的声明顺序：`database_url` 要从 `postgres_*` 文件里读口令，
# 而叠加文件里 database_url 排在 postgres_* 前面。照声明顺序走一遍，首次生成（CI 或
# 新部署）就会在 postgres_* 还不存在时去读它，直接报「找不到 postgres_* 密钥文件」；
# 本地因为以前生成过才看不出来。所以这里显式把 database_url 挪到最后：
# 依赖关系写在脚本里，叠加文件怎么排序都不影响。
ordered=()
for name in "${SECRET_FILES[@]}"; do
  [ "$name" = "database_url" ] || ordered+=("$name")
done
for name in "${SECRET_FILES[@]}"; do
  [ "$name" = "database_url" ] && ordered+=("$name")
done
SECRET_FILES=("${ordered[@]}")

pg_user="$(env_value POSTGRES_USER)"; pg_user="${pg_user:-bennett}"
pg_db="$(env_value POSTGRES_DB)"; pg_db="${pg_db:-bennett}"

write_secret() {
  local name="$1" value="$2" path="$SECRETS_DIR/$1"
  if [ -e "$path" ] && [ "$force" -eq 0 ]; then
    echo "  跳过（已存在）  $name"
    return 0
  fi
  # 不写结尾换行：pydantic-settings 读文件时会 strip，但 DSN 里多一个 \n 在某些
  # 客户端上会变成「库名末尾有个换行」这种极难查的错。裸值最省事。
  printf '%s' "$value" > "$path"
  chmod 600 "$path"
  echo "  已生成          $name"
}

echo "生成密钥文件到 $SECRETS_DIR"
for name in "${SECRET_FILES[@]}"; do
  case "$name" in
    auth_secret | provider_key_secret)
      write_secret "$name" "$(rand)"
      ;;
    database_url)
      # 必须与 postgres_* 那个文件里的口令一致，否则应用连不上库：症状是
      # /health/ready 的 database 项失败，而 Postgres 容器自己healthy。
      # 所以这里从已生成（或已存在）的 postgres_* 文件里读，而不是另起一个随机值。
      pg_secret_file="$(ls "$SECRETS_DIR" | grep -E '^postgres_' | head -n 1 || true)"
      if [ -z "$pg_secret_file" ]; then
        echo "错误：找不到 postgres_* 密钥文件，无法拼出 DATABASE_URL。" >&2
        exit 1
      fi
      pgpw="$(cat "$SECRETS_DIR/$pg_secret_file")"
      at=$'\x40'
      write_secret "$name" "postgresql+asyncpg://${pg_user}:${pgpw}${at}postgres:5432/${pg_db}"
      ;;
    postgres_*)
      # 文件名由叠加文件里的占位符决定，脚本只负责按这个名字写内容。
      # 已有数据卷的部署改这个值不会改库里的密码——官方镜像只在数据目录为空时读它。
      write_secret "$name" "$(rand)"
      ;;
    s3_access_key | s3_secret_key)
      write_secret "$name" "$(rand)"
      ;;
    litellm_api_key | tavily_api_key)
      # 不是每个部署都有：本地 LiteLLM 网关通常不校验 key，Tavily 可能根本没启用。
      # 生成**空文件**而不是跳过——compose 的 `secrets:` 要求文件存在，
      # 而空值在 Settings 里等于「未配置」（占位值与空串都按 falsy 处理）。
      write_secret "$name" ""
      ;;
    *)
      write_secret "$name" "$(rand)"
      ;;
  esac
done

echo
echo "完成。检查清单："
echo "  - 权限：ls -l $SECRETS_DIR   （应为 -rw-------，目录 drwx------）"
echo "  - 不进版本库：git status --short $SECRETS_DIR   （只应看到 README.md）"
echo "  - secrets/database_url 里的口令必须与 secrets/postgres_* 一致（本脚本已保证）"
echo
echo "起服务："
echo "  docker compose -f docker-compose.yml -f docker-compose.secrets.yml --profile app up -d --build"
echo
echo "提示：叠加文件要求 .env 里有非空的 Postgres 口令变量（见 .env.example 的「Postgres 口令」一段）。"
echo "      它只用于 compose 插值，叠加文件会把这个变量在容器里置空，不会进进程环境。"
