import { Link } from '@tanstack/react-router'
import {
  AlertTriangle,
  ArrowRight,
  CheckCircle2,
  CircleSlash,
} from 'lucide-react'
import { Button } from '@/components/ui/button'

export type Issue = {
  id: string
  tone: 'warn' | 'danger'
  title: string
  detail: string
  to: '/providers' | '/users'
  cta: string
}

type IssuesPanelProps = {
  issues: Issue[]
  /** 数据还没齐：此时「没有问题」只是没查完，不能说成「没毛病」。 */
  loading: boolean
}

export function IssuesPanel({ issues, loading }: IssuesPanelProps) {
  if (issues.length === 0) {
    return (
      <div className='flex items-center gap-2 rounded-lg border border-emerald-500/30 bg-emerald-500/5 px-3 py-3 text-sm text-emerald-700 dark:text-emerald-300'>
        <CheckCircle2 className='size-4 shrink-0' aria-hidden='true' />
        {loading ? '正在检查…' : '没有发现需要处理的问题。'}
      </div>
    )
  }

  return (
    <ul className='space-y-2'>
      {issues.map((issue) => (
        <li
          key={issue.id}
          className='flex flex-wrap items-start gap-3 rounded-lg border bg-card px-3 py-2.5'
        >
          <span
            className={
              issue.tone === 'danger'
                ? 'mt-0.5 shrink-0 text-destructive'
                : 'mt-0.5 shrink-0 text-amber-600 dark:text-amber-400'
            }
          >
            {issue.tone === 'danger' ? (
              <CircleSlash className='size-4' aria-hidden='true' />
            ) : (
              <AlertTriangle className='size-4' aria-hidden='true' />
            )}
          </span>
          <div className='min-w-0 flex-1'>
            <div className='text-sm font-medium'>{issue.title}</div>
            <p className='mt-0.5 text-xs leading-relaxed text-muted-foreground'>
              {issue.detail}
            </p>
          </div>
          <Button variant='outline' size='sm' asChild>
            <Link to={issue.to}>
              {issue.cta}
              <ArrowRight className='size-3' />
            </Link>
          </Button>
        </li>
      ))}
    </ul>
  )
}
