# 上游基线与同步

`admin-frontend/` 是 [satnaing/shadcn-admin](https://github.com/satnaing/shadcn-admin) 的
**整包 fork**，通过 `git subtree` 引入，不是逐文件搬过来的。这样上游更新可以直接合并，
而不是每次人工比对。

## 当前基线

| 项 | 值 |
| --- | --- |
| 上游仓库 | `https://github.com/satnaing/shadcn-admin.git` |
| 上游分支 | `main` |
| 引入方式 | `git subtree --squash` |
| 基线提交 | `de00d9a`（squash 进本仓库的提交见 `git log -- admin-frontend`） |
| 上游版本 | `package.json` 里的 `version`（基线时为 2.2.1） |

## 更新上游

在仓库根目录执行：

```bash
scripts/update-admin-frontend.sh
# 等价于：
# git subtree pull --prefix admin-frontend \
#   https://github.com/satnaing/shadcn-admin.git main --squash
```

拉完后必须重新验证（CI 同款）：

```bash
cd admin-frontend
npm install          # 更新 package-lock.json
python3 ../scripts/check_frontend_deps.py
npm run lint
npm run typecheck
npm test
npm run build
```

> 不要运行 `pnpm install`：本仓库 CI 用 `npm ci`，`package-lock.json` 是唯一锁文件。

## 本地定制（冲突高发区）

新增（上游没有，合并时一般不会冲突）：

- `src/features/overview/**` — 概览页
- `src/features/providers/**` — 模型提供商与模型管理
- `src/features/accounts/**` — 用户管理
- `src/features/auth/no-access.tsx` — 「已登录但角色不够」页
- `src/routes/_authenticated/{overview,providers,users}.tsx`、`src/routes/forbidden.tsx`
- `src/lib/{api,admin,auth,auth-redirect,query-keys,query-client,use-sign-out}.ts` — 业务接口层
- `src/lib/{admin,schemas,query-client}.test.ts` — node 环境单测

修改（上游改动这些文件时需要人工合并）：

- `package.json` — 共享依赖版本与 `client-frontend/` 对齐（CI 的 `check_frontend_deps.py` 会比对），
  测试脚本改为 node 环境。
- `vite.config.ts` — dev 端口 5174、`/api` 代理、vitest node 配置。
- `index.html` — 标题、favicon、首屏主题引导。
- `src/main.tsx` — 401 → 清缓存 + `router.invalidate()`；写操作失败统一 toast。
- `src/routes/_authenticated/route.tsx` — 四态登录守卫（加载 / 未登录 / 无权限 / 已登录）。
- `src/routes/_authenticated/index.tsx` — `/` 重定向到 `/overview`。
- `src/routes/(auth)/sign-in.tsx` — 已登录回跳。
- `src/features/auth/sign-in/**`、`src/features/auth/auth-layout.tsx` — 真实登录表单与品牌。
- `src/components/layout/{app-sidebar,app-title,nav-user}.tsx` — 真实用户与三项菜单。
- `src/components/layout/data/sidebar-data.ts` — 导航表。
- `src/components/{profile-dropdown,sign-out-dialog}.tsx` — 真实身份与登出。
- `src/assets/logo.tsx` — Bennett 标记。

已删除的上游文件（`git subtree pull` 时如被重新加回，按需再删）：

- `pnpm-lock.yaml`、`pnpm-workspace.yaml` — 本仓库 CI 用 `npm ci`，锁文件只保留 `package-lock.json`

- `src/features/{apps,chats,dashboard,settings,tasks,users}`
- `src/routes/(auth)/{forgot-password,otp,sign-in-2,sign-up}.tsx`
- `src/routes/(errors)/**`、`src/routes/_authenticated/{apps,chats,errors,help-center,settings,tasks}/**`
- 上游的浏览器组件测试（仓库 CI 不安装 Playwright 浏览器）
- `src/assets/brand-icons/**`、`src/assets/custom/**` — 无引用（custom 仅被已删的 `config-drawer` 引用）
- `src/components/{coming-soon,config-drawer,date-picker,long-text,select-dropdown}.tsx`、`src/components/data-table/**`、`src/components/layout/{sidebar-sponsors,team-switcher,top-nav}.tsx`、`src/hooks/use-table-url-state.ts`、`src/lib/show-submitted-data.tsx` — 无引用
- `src/features/errors/{forbidden,maintenance-error,unauthorized-error}.tsx` — 只有 `general-error` / `not-found-error` 在用（`routes/__root.tsx`）
- `src/test-utils/tanstack-table.ts` — 上游浏览器组件测试的 mock，随那些测试一并删除

## 合并冲突的处理原则

1. **业务页面以本仓库为准**：`features/{overview,providers,accounts}` 是产品代码。
2. **上游基础组件尽量保持原样**：`components/ui/**`、`context/**`、`hooks/**` 能接受上游改动就接受，
   本地只有在类型/行为确实不兼容时才改。
3. **接入点冲突逐个看**：`main.tsx`、`_authenticated/route.tsx`、`sidebar-data.ts`、`package.json`
   是本地与上游都会改的文件，冲突时保留本地业务所需的部分，再补上游新增。
4. 合并后跑一遍上面的验证清单，尤其是 `check_frontend_deps.py`。
