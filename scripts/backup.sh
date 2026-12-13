#!/usr/bin/env bash
# 备份 Postgres：pg_dump 导出到 backup/，同名生成 sha256 校验文件，并只保留最近 N 份。
#
# 用法：
#   bash scripts/backup.sh                # 真备份：导出 + 校验 + 保留最近 BACKUP_KEEP 份（默认 14）
#   bash scripts/backup.sh --dry-run      # 只打印将执行的命令与保留计划，不导出、不删除（无 docker 时可自检）
#
# 环境变量：
#   POSTGRES_USER / POSTGRES_DB   默认都是 bennett（与 docs/guide/deployment.md 的口径一致）
#   BACKUP_KEEP                   保留份数，必须是正整数；非法值直接拒绝执行
#   BACKUP_DIR                    默认仓库根下的 backup/（已在 .gitignore 中忽略）
#
# 失败语义：任一步失败都以非零码退出到 stderr，且**不做保留清理**——pg_dump 失败时
# 绝不能把旧备份也删了。导出先写临时文件，成功才改名落盘，所以失败不会留下一份
# 看起来像备份、实际是半截文件的 .dump。
#
# 恢复（本脚本只备份、不自动恢复；恢复是人手确认动作，完整步骤见 docs/guide/deployment.md「备份」）：
#   (cd backup && shasum -a 256 -c <文件名>.dump.sha256)          # 恢复前先校验（Linux 用 sha256sum -c）
#   docker compose stop app
#   docker compose exec -T postgres pg_restore -U bennett -d bennett --clean --if-exists < backup/<文件名>.dump
#   docker compose --profile app up -d
#
# 提醒：定期在隔离库实测一次恢复并验证能登录、能查会话——没实测过的备份不能算备份。
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT"

POSTGRES_USER="${POSTGRES_USER:-bennett}"
POSTGRES_DB="${POSTGRES_DB:-bennett}"
BACKUP_DIR="${BACKUP_DIR:-$ROOT/backup}"
KEEP="${BACKUP_KEEP:-14}"

usage() {
  cat <<'EOF'
用法：bash scripts/backup.sh [--dry-run]
  （无参数）  真备份到 backup/，并只保留最近 BACKUP_KEEP 份（默认 14）
  --dry-run   只打印将执行的命令与保留计划，不导出、不删除
环境变量：POSTGRES_USER / POSTGRES_DB（默认 bennett）、BACKUP_KEEP（正整数）、BACKUP_DIR
EOF
}

dry_run=0
for arg in "$@"; do
  case "$arg" in
    --dry-run) dry_run=1 ;;
    -h | --help) usage; exit 0 ;;
    *)
      echo "错误：未知参数 '$arg'。" >&2
      usage >&2
      exit 2
      ;;
  esac
done

# BACKUP_KEEP 非法就拒绝执行——在导出/删除任何东西之前。把它当默认 14 蒙混过去，
# 会让「保留几份」这件事变成猜的：猜大删不掉、猜小把备份删没。
case "$KEEP" in
  '' | *[!0-9]*)
    echo "错误：BACKUP_KEEP 必须是正整数，得到 '${KEEP:-<空>}'。" >&2
    exit 2
    ;;
esac
if [ "$KEEP" -lt 1 ]; then
  echo "错误：BACKUP_KEEP 必须是正整数，得到 '${KEEP}'。" >&2
  exit 2
fi

# UTC 时间戳拼进文件名：字典序即时间序，保留策略按文件名倒序取最近 N 份才成立。
timestamp="$(date -u +%Y%m%dT%H%M%SZ)"
filename="${POSTGRES_DB}-${timestamp}.dump"
final_path="$BACKUP_DIR/$filename"
tmp_path="$BACKUP_DIR/.${filename}.tmp"

dump_command="docker compose exec -T postgres pg_dump -U ${POSTGRES_USER} -d ${POSTGRES_DB} -Fc"

# 现有 dump 按文件名倒序（即最新在前）逐行输出；backup/ 不存在或还没有 dump 时输出空。
# 文件名由本脚本生成（无空格无换行），逐行读取安全。全程走管道 + while、不碰数组：
# macOS 自带 bash 3.2 下空数组在 set -u 里展开会报错，mapfile 也只在 bash 4+ 有。
list_dumps() {
  [ -d "$BACKUP_DIR" ] || return 0
  local f
  for f in "$BACKUP_DIR"/*.dump; do
    [ -e "$f" ] || continue
    printf '%s\n' "$f"
  done | sort -r
}

# 从 stdin 的「最新在前」列表里逐行判定：输出 "KEEP<TAB><路径>" 或 "DELETE<TAB><路径>"。
# 份数口径是 dump 份数：一份 dump 带一份同名 .sha256，删 dump 时连校验文件一起删。
retention_plan() {
  local keep="$1" path n=0
  while IFS= read -r path; do
    [ -n "$path" ] || continue
    n=$((n + 1))
    if [ "$n" -le "$keep" ]; then
      printf 'KEEP\t%s\n' "$path"
    else
      printf 'DELETE\t%s\n' "$path"
    fi
  done
}

# 校验行只写文件名（在 backup/ 内生成），因为恢复时校验方在 backup/ 里执行
# `sha256sum -c <文件>.dump.sha256`，写绝对路径会让文件一挪位置就对不上。
sha256_of() {
  if command -v sha256sum >/dev/null 2>&1; then
    (cd "$BACKUP_DIR" && sha256sum "$1")
  elif command -v shasum >/dev/null 2>&1; then
    (cd "$BACKUP_DIR" && shasum -a 256 "$1")
  else
    echo "错误：找不到 sha256sum 或 shasum，无法生成校验文件。" >&2
    return 1
  fi
}

if [ "$dry_run" -eq 1 ]; then
  echo "[dry-run] 不执行 pg_dump，不删除任何文件；以下仅为计划："
  echo "[dry-run] 将创建备份目录（如不存在）: $BACKUP_DIR"
  echo "[dry-run] 将执行: $dump_command > $tmp_path"
  echo "[dry-run] 成功后改名落盘: $tmp_path -> $final_path"
  echo "[dry-run] 将在 $BACKUP_DIR 内生成校验并写入: $final_path.sha256"
  if [ -e "$final_path" ]; then
    echo "[dry-run] 警告：目标文件已存在，正式执行会拒绝覆盖（同秒重跑请等到下一秒）。"
  fi
  echo "[dry-run] 保留计划（最近 ${KEEP} 份，含即将生成的这一份）："
  {
    printf '%s\n' "$final_path"
    list_dumps
  } | retention_plan "$KEEP" | while IFS="$(printf '\t')" read -r action path; do
    case "$action" in
      KEEP) echo "[dry-run]   KEEP   $path" ;;
      DELETE) echo "[dry-run]   DELETE $path 及 $path.sha256" ;;
    esac
  done
  echo "[dry-run] 结束：未导出，未删除。"
  exit 0
fi

if [ -e "$final_path" ]; then
  echo "错误：目标备份文件已存在，拒绝覆盖：${final_path}（同秒重跑请等到下一秒）。" >&2
  exit 1
fi

mkdir -p "$BACKUP_DIR"

# 导出失败即非零退出、只删自己这份半截临时文件，保留清理一步不做（旧备份原样保留）。
if ! docker compose exec -T postgres pg_dump -U "$POSTGRES_USER" -d "$POSTGRES_DB" -Fc > "$tmp_path"; then
  echo "错误：pg_dump 失败，未生成备份；旧备份未做保留清理。" >&2
  rm -f "$tmp_path"
  exit 1
fi
mv "$tmp_path" "$final_path"

if ! sha256_of "$filename" > "$final_path.sha256"; then
  echo "错误：校验文件生成失败；本次保留清理跳过，已落盘的 dump 为：$final_path" >&2
  exit 1
fi

size_bytes="$(wc -c < "$final_path" | tr -d ' ')"
echo "备份完成: ${final_path}（${size_bytes} bytes）"
echo "校验文件: $final_path.sha256"

# 保留清理：删除前逐条把路径写到日志，再删 dump 及其校验文件。
deleted=0
kept=0
while IFS="$(printf '\t')" read -r action path; do
  case "$action" in
    KEEP) kept=$((kept + 1)) ;;
    DELETE)
      echo "删除旧备份: $path"
      if [ -e "$path.sha256" ]; then
        echo "删除旧备份校验: $path.sha256"
      fi
      rm -f "$path" "$path.sha256"
      deleted=$((deleted + 1))
      ;;
  esac
done < <(list_dumps | retention_plan "$KEEP")

echo "保留策略: 保留最近 ${KEEP} 份 dump（当前保留 ${kept} 份，本次删除 ${deleted} 份旧备份）。"
