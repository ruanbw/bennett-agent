import type { ToolAuditRead } from '@/lib/admin'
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
  approvalSourceLabel,
  argsHashPrefix,
  formatAuditTime,
  formatDurationMs,
  resultStatusLabel,
  riskLevelLabel,
  shortenId,
} from '../lib/audit-format'

type ToolAuditTableProps = {
  rows: ToolAuditRead[]
  /** 首屏（还没有任何数据）——与「取数中但有旧数据」区分开。 */
  loading: boolean
  /** 任一请求在飞（翻页/改筛选）：整表降透明度。 */
  fetching: boolean
  /** 空态文案由调用方按当前筛选决定（如「暂无审计记录」）。 */
  emptyText: string
  hasFilters: boolean
  onClearFilters: () => void
}

const COLUMN_COUNT = 9

/**
 * 结果徽章色：真执行成功用主色、失败用危险色、未执行的拒绝/暂缓用弱色。
 * 未知取值落到 outline 且文案原样显示（见 `resultStatusLabel` 的兜底）。
 */
function resultBadgeVariant(
  status: string
): 'default' | 'destructive' | 'secondary' | 'outline' {
  switch (status) {
    case 'success':
      return 'default'
    case 'error':
      return 'destructive'
    case 'denied':
    case 'deferred':
      return 'secondary'
    default:
      return 'outline'
  }
}

function riskBadgeVariant(
  riskLevel: string
): 'destructive' | 'secondary' | 'outline' {
  switch (riskLevel) {
    case 'dangerous':
      return 'destructive'
    case 'safe_write':
      return 'secondary'
    default:
      return 'outline'
  }
}

/**
 * 工具审计表（只读）：时间、用户/会话（截短展示，悬停看全量标识）、工具名（等宽）、
 * 风险等级、审批来源与结果（中文标签为主、后端原值在下方小字，映射语义见
 * `lib/audit-format.ts`）、耗时、参数摘要。
 *
 * 参数摘要是这页的隐私边界：只显示 `args_hash` 前 8 位（不放全量悬停）加参数键名
 * 标签。后端不存参数值（只有哈希与键名），这页同样绝不显示任何参数值。
 */
export function ToolAuditTable({
  rows,
  loading,
  fetching,
  emptyText,
  hasFilters,
  onClearFilters,
}: ToolAuditTableProps) {
  return (
    <Card className='gap-0 overflow-hidden py-0'>
      <Table aria-busy={fetching}>
        <TableHeader>
          <TableRow>
            <TableHead>时间</TableHead>
            <TableHead>用户</TableHead>
            <TableHead>会话</TableHead>
            <TableHead>工具</TableHead>
            <TableHead>风险等级</TableHead>
            <TableHead>审批来源</TableHead>
            <TableHead>结果</TableHead>
            <TableHead>耗时</TableHead>
            <TableHead>参数摘要</TableHead>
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
                <TableCell
                  className='align-top font-mono text-xs'
                  title={row.user_id}
                >
                  {shortenId(row.user_id)}
                </TableCell>
                <TableCell className='align-top font-mono text-xs'>
                  {row.conversation_id ? (
                    <span title={row.conversation_id}>
                      {shortenId(row.conversation_id)}
                    </span>
                  ) : (
                    '—'
                  )}
                </TableCell>
                <TableCell className='align-top font-mono text-sm'>
                  {row.tool_name}
                </TableCell>
                <TableCell className='align-top'>
                  {row.risk_level ? (
                    <Badge variant={riskBadgeVariant(row.risk_level)}>
                      {riskLevelLabel(row.risk_level)}
                    </Badge>
                  ) : (
                    <span className='text-muted-foreground'>—</span>
                  )}
                </TableCell>
                <TableCell className='align-top whitespace-nowrap'>
                  <div className='text-sm'>
                    {approvalSourceLabel(row.approval_source)}
                  </div>
                  <div className='mt-0.5 font-mono text-xs text-muted-foreground'>
                    {row.approval_source}
                  </div>
                </TableCell>
                <TableCell className='align-top whitespace-nowrap'>
                  <Badge variant={resultBadgeVariant(row.result_status)}>
                    {resultStatusLabel(row.result_status)}
                  </Badge>
                  <div className='mt-0.5 font-mono text-xs text-muted-foreground'>
                    {row.result_status}
                  </div>
                </TableCell>
                <TableCell className='align-top whitespace-nowrap tabular-nums'>
                  {formatDurationMs(row.duration_ms)}
                </TableCell>
                <TableCell className='align-top whitespace-normal'>
                  <div className='font-mono text-xs'>
                    {argsHashPrefix(row.args_hash)}
                  </div>
                  {row.arg_keys.length > 0 ? (
                    <div className='mt-1 flex max-w-56 flex-wrap gap-1'>
                      {row.arg_keys.map((key) => (
                        <Badge
                          key={key}
                          variant='outline'
                          className='font-mono text-[11px]'
                        >
                          {key}
                        </Badge>
                      ))}
                    </div>
                  ) : (
                    <div className='mt-0.5 text-xs text-muted-foreground'>
                      无参数
                    </div>
                  )}
                </TableCell>
              </TableRow>
            ))
          )}
        </TableBody>
      </Table>
    </Card>
  )
}
