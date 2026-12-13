import { z } from 'zod'
import { createFileRoute } from '@tanstack/react-router'
import { ToolAudit } from '@/features/audit/tool-audit'

/**
 * 工具审计的 URL 状态：用户、工具名、审批来源、创建时间窗、分页（模式同用户列表页）。
 *
 * `approvalSource` 用枚举锁住四个后端合法取值（空串 = 不筛选）：在入口拦下拼错的
 * 来源，与后端 pattern 返回 422 是同一意图，但少一次无谓往返。
 */
export const toolAuditSearchSchema = z.object({
  userId: z.string().optional().catch(''),
  toolName: z.string().optional().catch(''),
  approvalSource: z
    .enum(['', 'preauthorized', 'approved', 'denied', 'deferred'])
    .optional()
    .catch(''),
  createdFrom: z.string().optional().catch(''),
  createdTo: z.string().optional().catch(''),
  page: z.coerce.number().int().min(1).optional().catch(1),
  pageSize: z.coerce.number().int().min(1).max(200).optional().catch(20),
})

export type ToolAuditSearch = z.infer<typeof toolAuditSearchSchema>

export const Route = createFileRoute('/_authenticated/tool-audit')({
  validateSearch: toolAuditSearchSchema,
  component: ToolAudit,
})
