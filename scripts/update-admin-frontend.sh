#!/usr/bin/env bash
# 从 shadcn-admin 上游更新管理端（admin-frontend/ 是 git subtree）。
#
# 用法：
#   scripts/update-admin-frontend.sh
#   SHADCN_ADMIN_REMOTE=https://github.com/your-fork/shadcn-admin.git \
#   SHADCN_ADMIN_BRANCH=main scripts/update-admin-frontend.sh
#
# 合并后如有冲突：按 admin-frontend/UPSTREAM.md 的「合并冲突处理原则」处理，
# 然后重新跑 lint / typecheck / test / build。
set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
UPSTREAM_REMOTE="${SHADCN_ADMIN_REMOTE:-https://github.com/satnaing/shadcn-admin.git}"
UPSTREAM_BRANCH="${SHADCN_ADMIN_BRANCH:-main}"

if ! git -C "$REPO_ROOT" diff --quiet || ! git -C "$REPO_ROOT" diff --cached --quiet; then
  echo "工作区有未提交的改动，先提交或 stash 再更新。" >&2
  exit 1
fi

echo "从 $UPSTREAM_REMOTE ($UPSTREAM_BRANCH) 更新 admin-frontend/ ..."
git -C "$REPO_ROOT" subtree pull --prefix admin-frontend "$UPSTREAM_REMOTE" "$UPSTREAM_BRANCH" --squash

cat <<'EOF'

更新完成。请重新验证：

  cd admin-frontend
  npm install
  python3 ../scripts/check_frontend_deps.py
  npm run lint
  npm run typecheck
  npm test
  npm run build

如果 package.json 的共享依赖被上游改动，按 check_frontend_deps.py 的提示对齐到
client-frontend/ 的版本；冲突处理原则见 admin-frontend/UPSTREAM.md。
EOF
