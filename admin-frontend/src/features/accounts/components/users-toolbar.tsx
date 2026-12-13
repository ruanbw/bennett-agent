import { useEffect, useRef, useState } from 'react'
import { Loader2, Search as SearchIcon, X } from 'lucide-react'
import { type UserStatusFilter } from '@/lib/admin'
import { Button } from '@/components/ui/button'
import { Input } from '@/components/ui/input'

/** 输入防抖时长：够短（改一个字不用等），够长（连续敲字只发一次请求）。 */
const SEARCH_DEBOUNCE_MS = 350

const STATUS_OPTIONS: Array<{ value: UserStatusFilter; label: string }> = [
  { value: 'all', label: '全部' },
  { value: 'active', label: '正常' },
  { value: 'banned', label: '已封禁' },
]

type UsersToolbarProps = {
  /** 已写进 URL 的搜索词（唯一事实来源）。 */
  query: string
  status: UserStatusFilter
  /** 正在取数（换页/改筛选都会置位）：输入框右侧给一个「还在搜」的提示。 */
  fetching: boolean
  onQueryChange: (query: string) => void
  onStatusChange: (status: UserStatusFilter) => void
  onReset: () => void
}

/**
 * 用户筛选工具条：邮箱搜索（防抖）+ 状态分段 + 重置。
 *
 * 输入框是**受控的本地草稿**，不是每次按键都改 URL：用户量上万时每个字符一次请求
 * 既慢又会让表格不停闪。停止输入 `SEARCH_DEBOUNCE_MS` 后才提交。
 *
 * 两个方向都要同步，所以用 `committedRef` 记住「最近一次写回 URL 的值」：它能区分
 * 「这次 URL 变化是我自己写的」（不必回灌输入框）与「是外部改的」（重置、浏览器
 * 前进/后退，要回灌）。只比较 URL 与草稿会把用户正在输入的字冲掉——例如用户已敲到
 * `abc`，上一次提交 `ab` 的回包到达时把输入框改回 `ab`。
 */
export function UsersToolbar({
  query,
  status,
  fetching,
  onQueryChange,
  onStatusChange,
  onReset,
}: UsersToolbarProps) {
  const [draft, setDraft] = useState(query)
  const committedRef = useRef(query)

  // 草稿 → URL：停止输入后才提交
  useEffect(() => {
    if (draft === committedRef.current) return

    const timer = setTimeout(() => {
      const next = draft.trim()
      committedRef.current = next
      if (next !== draft) setDraft(next)
      onQueryChange(next)
    }, SEARCH_DEBOUNCE_MS)

    return () => clearTimeout(timer)
  }, [draft, onQueryChange])

  // URL → 草稿：只在「URL 被外部改动」时回灌，不打断正在输入的用户
  useEffect(() => {
    if (query === committedRef.current) return
    committedRef.current = query
    setDraft(query)
  }, [query])

  /** 重置要连输入框里的草稿一起清掉，否则防抖计时器会把刚清空的词又提交回去。 */
  const handleReset = () => {
    committedRef.current = ''
    setDraft('')
    onReset()
  }

  const canReset = query !== '' || status !== 'all' || draft !== ''

  return (
    <div className='flex flex-wrap items-center gap-2'>
      <form
        role='search'
        onSubmit={(event) => {
          // 回车立即提交：等 350ms 的防抖对「已经想好要搜什么」的人是纯粹的延迟
          event.preventDefault()
          const next = draft.trim()
          committedRef.current = next
          if (next !== draft) setDraft(next)
          if (next !== query) onQueryChange(next)
        }}
        className='min-w-0'
      >
        <div className='relative w-full max-w-xs min-w-48'>
          <SearchIcon
            className='pointer-events-none absolute top-1/2 left-2.5 size-4 -translate-y-1/2 text-muted-foreground'
            aria-hidden='true'
          />
          <Input
            value={draft}
            onChange={(event) => setDraft(event.target.value)}
            placeholder='按邮箱搜索'
            aria-label='按邮箱搜索用户'
            autoComplete='off'
            className='pl-8'
          />
          {fetching ? (
            <Loader2
              className='absolute top-1/2 right-2.5 size-4 -translate-y-1/2 animate-spin text-muted-foreground'
              aria-hidden='true'
            />
          ) : null}
        </div>
      </form>

      <Button
        type='button'
        variant='outline'
        size='sm'
        onClick={handleReset}
        disabled={!canReset}
        className='gap-1'
      >
        <X className='size-3.5' aria-hidden='true' />
        重置
      </Button>

      {/* 状态分段：账号一多，「有哪些被封了」不能靠翻页找人 */}
      <div
        role='group'
        aria-label='按账号状态筛选'
        className='ms-auto flex items-center gap-1'
      >
        {STATUS_OPTIONS.map(({ value, label }) => (
          <Button
            key={value}
            type='button'
            size='sm'
            variant={status === value ? 'default' : 'outline'}
            aria-pressed={status === value}
            onClick={() => onStatusChange(value)}
          >
            {label}
          </Button>
        ))}
      </div>
    </div>
  )
}
