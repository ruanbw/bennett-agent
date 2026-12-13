import { createFileRoute, redirect } from '@tanstack/react-router'

import { AuthenticatedLayout } from '@/components/layout/authenticated-layout'
import { SessionError, SessionPending } from '@/features/auth/session-gate'
import { authKeys, canAccessAdmin, fetchCurrentUser } from '@/lib/auth'

/**
 * 登录与角色守卫：包住 `/sign-in`、`/forbidden` 之外的整棵路由树。
 *
 * 四态而不是三态：
 *
 * - **加载中**：`pendingComponent` 满屏居中，避免登录页闪一下又跳走；
 * - **未登录**：带原路径跳 `/sign-in`（登录成功后回跳）；
 * - **已登录且角色够**：渲染后台；
 * - **已登录但角色不够**：跳 `/forbidden` 明说「账号没问题，是权限不够」——
 *   把普通用户当成未登录会让他以为自己密码输错了，重输多少次都进不来。
 *
 * `/me` 的网络故障不算「未登录」：`errorComponent` 给「重试」，因为会话 cookie
 * 很可能还完全有效，让用户重输密码是拿一次网络抖动换一次重新登录。
 */
export const Route = createFileRoute('/_authenticated')({
  beforeLoad: async ({ context, location }) => {
    const user = await context.queryClient.ensureQueryData({
      queryKey: authKeys.me,
      queryFn: fetchCurrentUser,
      // 与 query-client 的全局 staleTime 一致：守卫和面板共用同一份探测结果
      staleTime: 15_000,
    })

    if (!user) {
      throw redirect({
        to: '/sign-in',
        search: { redirect: location.href },
      })
    }

    if (!canAccessAdmin(user)) {
      throw redirect({ to: '/forbidden' })
    }

    return { user }
  },
  component: AuthenticatedLayout,
  pendingComponent: SessionPending,
  errorComponent: SessionError,
})
