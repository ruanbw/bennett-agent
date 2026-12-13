import { Link } from '@tanstack/react-router'
import { ArrowRight, type LucideIcon } from 'lucide-react'
import { Card, CardContent } from '@/components/ui/card'

type StatCardProps = {
  icon: LucideIcon
  label: string
  /** 已格式化成显示文本时传 string（如本月 token 合计）；小整数计数直接传 number。 */
  value: number | string
  hint: string
  /**
   * 可选：给了才整卡是去对应管理页的链接。不给就是纯展示卡——没有对应详情页的
   * 统计（本月用量）不造一个跳向不存在路由的假链接。
   */
  to?: '/providers' | '/users'
  loading: boolean
}

/** 概览统计卡：有 `to` 时整张卡是去对应管理页的链接，否则纯展示。 */
export function StatCard({
  icon: Icon,
  label,
  value,
  hint,
  to,
  loading,
}: StatCardProps) {
  const card = (
    <Card
      className={
        to
          ? 'transition-colors group-hover:border-primary/40 group-hover:bg-accent/30'
          : undefined
      }
    >
      <CardContent className='flex items-start gap-3'>
        <span className='mt-0.5 flex size-9 shrink-0 items-center justify-center rounded-lg bg-primary/10 text-primary'>
          <Icon className='size-4' aria-hidden='true' />
        </span>
        <span className='min-w-0 flex-1'>
          <span className='block text-xs text-muted-foreground'>{label}</span>
          <span className='mt-0.5 block truncate text-2xl font-semibold tabular-nums'>
            {loading ? <span className='text-muted-foreground'>—</span> : value}
          </span>
          <span className='mt-0.5 block truncate text-xs text-muted-foreground'>
            {hint}
          </span>
        </span>
        {to ? (
          <ArrowRight className='mt-1 size-3.5 shrink-0 text-muted-foreground opacity-0 transition-opacity group-hover:opacity-100' />
        ) : null}
      </CardContent>
    </Card>
  )

  if (!to) return card

  return (
    <Link to={to} className='group block'>
      {card}
    </Link>
  )
}
