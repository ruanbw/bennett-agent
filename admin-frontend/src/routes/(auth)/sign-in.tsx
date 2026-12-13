import { z } from 'zod'
import { createFileRoute, isRedirect, redirect } from '@tanstack/react-router'
import { authKeys, fetchCurrentUser } from '@/lib/auth'
import { SignIn } from '@/features/auth/sign-in'

const searchSchema = z.object({
  redirect: z.string().optional(),
})

export const Route = createFileRoute('/(auth)/sign-in')({
  component: SignIn,
  validateSearch: searchSchema,
  beforeLoad: async ({ context }) => {
    // 已登录就直接回后台。探测失败（网络/后端不可达）不算已登录：
    // 留在登录页，表单上的错误比「跳回后台又立刻被踢回来」更好懂。
    try {
      const user = await context.queryClient.ensureQueryData({
        queryKey: authKeys.me,
        queryFn: fetchCurrentUser,
        staleTime: 15_000,
      })
      if (user) throw redirect({ to: '/overview', replace: true })
    } catch (error) {
      // redirect 是 throw 出来的，必须原样放行；其余（网络故障）留在登录页
      if (isRedirect(error)) throw error
    }
  },
})
