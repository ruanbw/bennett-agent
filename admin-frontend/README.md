# Bennett 管理后台

Bennett Agent 的独立管理后台：提供商与模型 CRUD、同步与测试连接、用户搜索分页、
封禁解封与改角色。

界面基于 [shadcn-admin](https://github.com/satnaing/shadcn-admin) 整包 fork（git subtree），
业务代码以增量目录叠加。上游同步方式见 [UPSTREAM.md](./UPSTREAM.md)。

## 技术栈

React 19 · Vite · TypeScript · TanStack Router（文件路由）· TanStack Query · TanStack Table ·
Tailwind CSS 4 · shadcn/ui（Radix）· zod · sonner

## 本地开发

```bash
npm install
npm run dev     # http://localhost:5174，/api 代理到 127.0.0.1:8000
```

认证走 HttpOnly cookie，与用户端共用同一个后端会话：在用户端登录过且角色是
`admin` / `superadmin`，打开后台就是已登录状态。

## 脚本

```bash
npm run dev         # 开发服务器（5174）
npm run build       # tsc -b && vite build
npm run typecheck   # tsc -b
npm run lint        # eslint
npm test            # vitest（node 环境，纯逻辑测试）
npm run check:deps  # 与 client-frontend/ 的共享依赖版本一致性守卫
```

## 目录

```
src/
  routes/          TanStack Router 文件路由（_authenticated 下有登录守卫）
  features/
    overview/      概览：统计卡、需要处理的问题、提供商一览
    providers/     提供商与模型管理
    accounts/      用户管理
    auth/          登录页与「没有权限」页
    errors/        404 / 500 等错误页
  components/      shadcn-admin 的布局与 UI 组件（上游）
  lib/             业务接口层：api/admin/auth/schemas/query-keys/query-client
  styles/          主题 token 与基础样式
```

## 权限

`admin` 与 `superadmin` 可以进入后台；改角色是 `superadmin` 专属。前端的按钮禁用只是
体验，后端 `/api/admin` 的 403 才是边界。会话失效（401）会清空缓存并重新探测登录态，
确认失效才回登录页。
