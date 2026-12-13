import { Link } from '@tanstack/react-router'
import { ArrowRight, type LucideIcon } from 'lucide-react'

import { Card, CardContent } from '@/components/ui/card'

type StatCardProps = {
  icon: LucideIcon
  label: string
  value: number
  hint: string
  to: '/providers' | '/users'
  loading: boolean
}

/** 概览统计卡：整张卡就是一个去对应管理页的链接。 */
export function StatCard({ icon: Icon, label, value, hint, to, loading }: StatCardProps) {
  return (
    <Link to={to} className='group block'>
      <Card className='transition-colors group-hover:border-primary/40 group-hover:bg-accent/30'>
        <CardContent className='flex items-start gap-3'>
          <span className='mt-0.5 flex size-9 shrink-0 items-center justify-center rounded-lg bg-primary/10 text-primary'>
            <Icon className='size-4' aria-hidden='true' />
          </span>
          <span className='min-w-0 flex-1'>
            <span className='block text-xs text-muted-foreground'>{label}</span>
            <span className='mt-0.5 block text-2xl font-semibold tabular-nums'>
              {loading ? <span className='text-muted-foreground'>—</span> : value}
            </span>
            <span className='mt-0.5 block truncate text-xs text-muted-foreground'>{hint}</span>
          </span>
          <ArrowRight className='mt-1 size-3.5 shrink-0 text-muted-foreground opacity-0 transition-opacity group-hover:opacity-100' />
        </CardContent>
      </Card>
    </Link>
  )
}
