import { type SVGProps } from 'react'
import { cn } from '@/lib/utils'

/**
 * 管理后台的标记：圆角方块里一个 B。
 *
 * 不引入位图：favicon 之外的场景（登录页、侧边栏）都用 currentColor 描边，
 * 深浅色主题下都能跟着文字色走。
 */
export function Logo({ className, ...props }: SVGProps<SVGSVGElement>) {
  return (
    <svg
      viewBox='0 0 24 24'
      xmlns='http://www.w3.org/2000/svg'
      height='24'
      width='24'
      className={cn('size-6', className)}
      aria-hidden='true'
      {...props}
    >
      <rect x='2' y='2' width='20' height='20' rx='6' fill='currentColor' />
      <path
        d='M8.5 6.5h4.2a2.6 2.6 0 0 1 0 5.2H8.5zM8.5 11.7h4.9a3 3 0 0 1 0 6H8.5z'
        fill='var(--background)'
      />
    </svg>
  )
}
