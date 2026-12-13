import { ChevronLeft, ChevronRight } from 'lucide-react'
import { cn } from '@/lib/utils'
import { Button } from '@/components/ui/button'
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from '@/components/ui/select'
import {
  PAGE_SIZE_OPTIONS,
  pageCountOf,
  pageItems,
  pageRangeText,
} from '../../accounts/lib/pagination'

type AuditPaginationProps = {
  /** 1 起，且已按 `useClampedPage` 纠正过越界。 */
  page: number
  pageSize: number
  total: number
  /** 取数中：所有控件禁用，避免连点翻页发出一串互相覆盖的请求。 */
  disabled: boolean
  onPageChange: (page: number) => void
  onPageSizeChange: (pageSize: number) => void
}

/**
 * 审计页的服务端分页器：布局与用户页一致（`UsersPagination` 的模式），纯逻辑
 * （页码窗口、区间文案、每页条数选项）直接复用用户页的 `lib/pagination`，
 * 两个列表页的翻页手感与显示口径因此不会各改各的。页码来自后端 `total`。
 */
export function AuditPagination({
  page,
  pageSize,
  total,
  disabled,
  onPageChange,
  onPageSizeChange,
}: AuditPaginationProps) {
  const pageCount = pageCountOf(total, pageSize)
  const items = pageItems(page, pageCount)
  const atFirst = page <= 1
  const atLast = page >= pageCount

  return (
    <div className='flex flex-wrap items-center justify-between gap-3 border-t px-3 py-2.5'>
      <p className='text-xs text-muted-foreground'>
        {pageRangeText(page, pageSize, total)}
        <span className='hidden sm:inline'>
          {' '}
          · 第 {page} / {pageCount} 页
        </span>
      </p>

      <div className='flex items-center gap-1'>
        <Button
          variant='outline'
          size='sm'
          onClick={() => onPageChange(page - 1)}
          disabled={disabled || atFirst}
          aria-label='上一页'
        >
          <ChevronLeft className='size-4' aria-hidden='true' />
          <span className='hidden sm:inline'>上一页</span>
        </Button>

        <div className='hidden items-center gap-1 sm:flex'>
          {items.map((item, index) =>
            item === 'ellipsis' ? (
              <span
                key={`ellipsis-${index}`}
                className='px-1 text-xs text-muted-foreground'
                aria-hidden='true'
              >
                …
              </span>
            ) : (
              <Button
                key={item}
                variant={item === page ? 'default' : 'outline'}
                size='sm'
                className={cn(
                  'min-w-8 px-2 tabular-nums',
                  item === page && 'pointer-events-none'
                )}
                aria-label={`第 ${item} 页`}
                aria-current={item === page ? 'page' : undefined}
                onClick={() => onPageChange(item)}
                disabled={disabled}
              >
                {item}
              </Button>
            )
          )}
        </div>

        <Button
          variant='outline'
          size='sm'
          onClick={() => onPageChange(page + 1)}
          disabled={disabled || atLast}
          aria-label='下一页'
        >
          <span className='hidden sm:inline'>下一页</span>
          <ChevronRight className='size-4' aria-hidden='true' />
        </Button>
      </div>

      <div className='flex items-center gap-2 text-xs text-muted-foreground'>
        <span>每页</span>
        <Select
          value={String(pageSize)}
          onValueChange={(value) => onPageSizeChange(Number(value))}
          disabled={disabled}
        >
          <SelectTrigger size='sm' className='w-[4.5rem]' aria-label='每页条数'>
            <SelectValue />
          </SelectTrigger>
          <SelectContent side='top'>
            {PAGE_SIZE_OPTIONS.map((option) => (
              <SelectItem key={option} value={String(option)}>
                {option}
              </SelectItem>
            ))}
          </SelectContent>
        </Select>
        <span>条</span>
      </div>
    </div>
  )
}
