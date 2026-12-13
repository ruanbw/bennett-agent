import { z } from 'zod'
import { createFileRoute } from '@tanstack/react-router'

import { Accounts } from '@/features/accounts'

/**
 * 用户列表的 URL 状态：搜索词、状态筛选、分页。
 *
 * 分页放在 URL 而不是组件 state 里：用户量可以上万，翻页等于换 query key，
 * 刷新/分享链接也要能回到同一页。
 */
export const usersSearchSchema = z.object({
  query: z.string().optional().catch(''),
  status: z.enum(['all', 'active', 'banned']).optional().catch('all'),
  page: z.coerce.number().int().min(1).optional().catch(1),
  pageSize: z.coerce.number().int().min(1).max(200).optional().catch(20),
})

export type UsersSearch = z.infer<typeof usersSearchSchema>

export const Route = createFileRoute('/_authenticated/users/')({
  validateSearch: usersSearchSchema,
  component: Accounts,
})
