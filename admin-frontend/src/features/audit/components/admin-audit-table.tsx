import type { AdminAuditRead } from '@/lib/admin'
import { Badge } from '@/components/ui/badge'
import { Button } from '@/components/ui/button'
import { Card } from '@/components/ui/card'
import {
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableHeader,
  TableRow,
} from '@/components/ui/table'
import {
  actorDisplayLabel,
  formatAuditTime,
  shortenId,
} from '../lib/audit-format'

type AdminAuditTableProps = {
  rows: AdminAuditRead[]
  /** 首屏（还没有任何数据）——与「取数中但有旧数据」区分开，文案口径同用户页表格。 */
  loading: boolean
  /** 任一请求在飞（翻页/改筛选）：整表降透明度。 */
  fetching: boolean
  /** 空态文案由调用方按当前筛选决定（如「暂无审计记录」）。 */
  emptyText: string
  hasFilters: boolean
  onClearFilters: () => void
}

const COLUMN_COUNT = 6

/**
 * 管理动作审计表（只读）：时间、操作者（邮箱快照，无操作者显示「系统/脚本」）、
 * 动作、目标类型与目标 id、变更字段（字段名数组渲染成标签）、来源 IP。
 * `changed_fields` 只有字段名——后端从不存值，这页也没有任何可点的行操作。
 */
export function AdminAuditTable({
  rows,
  loading,
  fetching,
  emptyText,
  hasFilters,
  onClearFilters,
}: AdminAuditTableProps) {
  return (
    <Card className='gap-0 overflow-hidden py-0'>
      <Table aria-busy={fetching}>
        <TableHeader>
          <TableRow>
            <TableHead>时间</TableHead>
            <TableHead>操作者</TableHead>
            <TableHead>动作</TableHead>
            <TableHead>目标</TableHead>
            <TableHead>变更字段</TableHead>
            <TableHead>IP</TableHead>
          </TableRow>
        </TableHeader>
        <TableBody
          className={
            fetching && !loading
              ? 'opacity-60 transition-opacity'
              : 'transition-opacity'
          }
        >
          {loading ? (
            <TableRow>
              <TableCell
                colSpan={COLUMN_COUNT}
                className='h-24 text-center text-muted-foreground'
              >
                正在加载审计记录…
              </TableCell>
            </TableRow>
          ) : rows.length === 0 ? (
            <TableRow>
              <TableCell
                colSpan={COLUMN_COUNT}
                className='h-24 text-center text-muted-foreground'
              >
                <div className='flex flex-col items-center gap-2'>
                  <span>{emptyText}</span>
                  {hasFilters ? (
                    <Button
                      variant='outline'
                      size='sm'
                      onClick={onClearFilters}
                    >
                      清除筛选
                    </Button>
                  ) : null}
                </div>
              </TableCell>
            </TableRow>
          ) : (
            rows.map((row) => (
              <TableRow key={row.id}>
                <TableCell className='align-top whitespace-nowrap tabular-nums'>
                  <span title={row.created_at}>
                    {formatAuditTime(row.created_at)}
                  </span>
                </TableCell>
                <TableCell className='align-top'>
                  <div className='text-sm'>
                    {actorDisplayLabel(row.actor_email)}
                  </div>
                  {row.actor_user_id ? (
                    <div
                      className='mt-0.5 font-mono text-xs text-muted-foreground'
                      title={row.actor_user_id}
                    >
                      {shortenId(row.actor_user_id)}
                    </div>
                  ) : null}
                </TableCell>
                <TableCell className='align-top font-mono text-sm'>
                  {row.action}
                </TableCell>
                <TableCell className='align-top'>
                  <div className='text-sm'>{row.target_type}</div>
                  {row.target_id ? (
                    <div
                      className='mt-0.5 font-mono text-xs break-all text-muted-foreground'
                      title={row.target_id}
                    >
                      {shortenId(row.target_id, 12)}
                    </div>
                  ) : (
                    <div className='mt-0.5 text-xs text-muted-foreground'>
                      —
                    </div>
                  )}
                </TableCell>
                <TableCell className='align-top whitespace-normal'>
                  {row.changed_fields.length > 0 ? (
                    <div className='flex max-w-64 flex-wrap gap-1'>
                      {row.changed_fields.map((field) => (
                        <Badge
                          key={field}
                          variant='outline'
                          className='font-mono'
                        >
                          {field}
                        </Badge>
                      ))}
                    </div>
                  ) : (
                    <span className='text-muted-foreground'>—</span>
                  )}
                </TableCell>
                <TableCell className='align-top font-mono text-sm'>
                  {row.ip ?? '—'}
                </TableCell>
              </TableRow>
            ))
          )}
        </TableBody>
      </Table>
    </Card>
  )
}
