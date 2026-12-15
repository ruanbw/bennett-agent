/**
 * QueryClient 单例与默认策略。
 *
 * 与 shadcn-admin 上游的 `main.tsx` 内置客户端相比，这里多做两件事：
 *
 * - **只把 401 当成会话失效**，403/404 不重试也不登出。403 是「凭据有效、权限不够」，
 *   重试必然再 403；401 只有重新认证能救。
 * - **401 走注册进来的全局回调**：先清空 query cache，再让路由重新执行守卫
 *   （`router.invalidate()` 会重新探测 `/api/auth/me`）。这样代理偶发回一个 401 时，
 *   探测成功就能原地恢复；确认凭据失效才回登录页。
 *
 * 主体（登录身份）变化也必须清缓存：cache 是模块级单例，不清的话换账号后
 * `['admin','users']` / `['admin','providers']` 在 staleTime 内仍然命中，面板会先渲染
 * 上一个账号的邮箱列表与密钥指纹。
 */
import { QueryCache, QueryClient } from '@tanstack/react-query'
import { AdminApiError } from '@/lib/admin'

/** 401 的处理入口。由 `main.tsx` 在创建路由后注册。 */
let onUnauthorized: (() => void) | null = null

export function setUnauthorizedHandler(handler: (() => void) | null): void {
  onUnauthorized = handler
}

/**
 * 造一个 401 处理器：**先清空 query cache，再重新执行路由守卫**。
 *
 * 顺序不能反：先探测的话，`/me` 一回来路由就切到登录页，用户点「登录」时清理还没
 * 发生（探测是 async，中间还有一次网络往返）。
 */
export function createUnauthorizedHandler(
  client: QueryClient,
  revalidateSession: () => void
): () => void {
  return () => {
    client.clear()
    revalidateSession()
  }
}

/** 主体（登录身份）变化时清空 query cache；返回是否真的清了。 */
export function clearQueriesForIdentityChange(
  client: QueryClient,
  previousEmail: string | null,
  nextEmail: string | null
): boolean {
  if (previousEmail === nextEmail) return false
  client.clear()
  return true
}

/**
 * 造一个带默认策略的 client。
 *
 * 导出工厂而不只导出单例，是为了让用例能建一个**独立**的 client：单例在测试之间共享
 * 缓存，一条用例的失败结果会被下一条读到。
 */
export function createQueryClient(): QueryClient {
  return new QueryClient({
    queryCache: new QueryCache({
      onError: (error) => {
        // 只在重试耗尽后触发（401/403 不重试，所以是立即触发）
        if (error instanceof AdminApiError && error.status === 401)
          onUnauthorized?.()
      },
    }),
    defaultOptions: {
      queries: {
        // 后台数据变动只来自管理员本人或同事，窗口重新聚焦时重取是有价值的
        refetchOnWindowFocus: true,
        staleTime: 15_000,
        retry: (failureCount, error) => {
          if (
            error instanceof AdminApiError &&
            [401, 403, 404].includes(error.status)
          )
            return false
          return failureCount < 1
        },
      },
      mutations: { retry: false },
    },
  })
}

export const queryClient = createQueryClient()

/**
 * 给 client 接上写操作的统一错误提示，同时保留查询侧的默认策略。
 *
 * `setDefaultOptions` 是整对象替换：只传 `{ mutations }` 会把 createQueryClient
 * 配的 queries.staleTime / retry 一起抹掉。所以先取出现有 defaults 再合并。
 */
export function setMutationErrorHandler(
  client: QueryClient,
  onError: (error: unknown) => void
): void {
  const defaults = client.getDefaultOptions()
  client.setDefaultOptions({
    ...defaults,
    mutations: {
      ...defaults.mutations,
      retry: false,
      onError,
    },
  })
}
