import { useQueryClient } from '@tanstack/react-query'
import { useNavigate } from '@tanstack/react-router'
import { toast } from 'sonner'

import { logout } from '@/lib/auth'

/**
 * 登出：调用后端删除会话 → 清空 query cache → 回登录页。
 *
 * 后端没确认登出时必须让用户看见（cookie 还在，刷新就会恢复登录），
 * 所以失败用 toast 明说，而不是默默跳走造成「已经退出」的错觉。
 */
export function useSignOut() {
  const queryClient = useQueryClient()
  const navigate = useNavigate()

  return async () => {
    const result = await logout()
    queryClient.clear()
    if (!result.ok) {
      toast.error(result.message ?? '登出未确认：服务端会话可能仍有效')
    }
    navigate({ to: '/sign-in', replace: true })
  }
}
