import { createFileRoute } from '@tanstack/react-router'

import { NoAccess } from '@/features/auth/no-access'

/** 已登录但角色不够：独立于后台外壳的一页说明。 */
export const Route = createFileRoute('/forbidden')({
  component: NoAccess,
})
