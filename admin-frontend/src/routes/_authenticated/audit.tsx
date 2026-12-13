import { z } from 'zod'
import { createFileRoute } from '@tanstack/react-router'
import { AdminAudit } from '@/features/audit'

/**
 * 管理动作审计的 URL 状态：动作、目标类型、时间窗、分页（模式同用户列表页）。
 *
 * 时间值存 `datetime-local` 的本地时间串（如 `2026-01-13T08:00`），发送前由页面
 * 用 `datetimeLocalToIso` 转成 ISO——后端收到的才是带时区的瞬间，URL 里则保持
 * 人类可读、刷新不丢。页大小上限 200 与后端 `limit` 的校验一致。
 */
export const adminAuditSearchSchema = z.object({
  action: z.string().optional().catch(''),
  targetType: z.string().optional().catch(''),
  start: z.string().optional().catch(''),
  end: z.string().optional().catch(''),
  page: z.coerce.number().int().min(1).optional().catch(1),
  pageSize: z.coerce.number().int().min(1).max(200).optional().catch(20),
})

export type AdminAuditSearch = z.infer<typeof adminAuditSearchSchema>

export const Route = createFileRoute('/_authenticated/audit')({
  validateSearch: adminAuditSearchSchema,
  component: AdminAudit,
})
