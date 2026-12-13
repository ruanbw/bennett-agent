import { useEffect, useRef, useState } from 'react'
import { cn } from '@/lib/utils'
import { Input } from '@/components/ui/input'
import { datetimeLocalToIso } from '../lib/audit-format'

/** 文本筛选防抖：够短（改一个字不用等），够长（连续敲字只提交一次）。与用户页搜索框同一时长。 */
const FILTER_DEBOUNCE_MS = 350

type DebouncedFilterInputProps = {
  /** 已写进 URL 的值（唯一事实来源）。 */
  value: string
  placeholder: string
  'aria-label': string
  onCommit: (value: string) => void
  className?: string
}

/**
 * 防抖文本筛选框（审计两页的文本筛选共用）。
 *
 * 输入框保留本地草稿而不是每次按键改 URL：停止输入 `FILTER_DEBOUNCE_MS` 或
 * 失焦时才提交（提交值统一 trim，纯空白按「不筛选」）。两个方向都要同步，用
 * `committedRef` 记住最近一次提交值，区分「URL 变化是我自己写的」（不回灌草稿）
 * 与「外部改的」（重置、浏览器前进/后退，要回灌）——只比 URL 和草稿会把正在
 * 输入的字冲掉。重置由父级靠改 `key` 整体重挂输入框完成，旧计时器随卸载清除。
 */
export function DebouncedFilterInput({
  value,
  placeholder,
  'aria-label': ariaLabel,
  onCommit,
  className,
}: DebouncedFilterInputProps) {
  const [draft, setDraft] = useState(value)
  const committedRef = useRef(value)

  const commit = (raw: string) => {
    const next = raw.trim()
    committedRef.current = next
    if (next !== raw) setDraft(next)
    onCommit(next)
  }

  // 草稿 → URL：停止输入后才提交
  useEffect(() => {
    if (draft === committedRef.current) return
    const timer = setTimeout(() => commit(draft), FILTER_DEBOUNCE_MS)
    return () => clearTimeout(timer)
    // commit 每次渲染都是新函数，只依赖它真正读到的草稿即可
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [draft])

  // URL → 草稿：只在「URL 被外部改动」时回灌，不打断正在输入的用户
  useEffect(() => {
    if (value === committedRef.current) return
    committedRef.current = value
    setDraft(value)
  }, [value])

  return (
    <Input
      value={draft}
      onChange={(event) => setDraft(event.target.value)}
      placeholder={placeholder}
      aria-label={ariaLabel}
      autoComplete='off'
      onBlur={() => {
        if (draft !== committedRef.current) commit(draft)
      }}
      className={cn('w-full', className)}
    />
  )
}

type DateTimeFilterInputProps = {
  /** `datetime-local` 的值（已进 URL 的本地时间串，空串 = 不筛选）。 */
  value: string
  'aria-label': string
  onCommit: (value: string) => void
  className?: string
}

/**
 * 时间窗输入（原生 `datetime-local`，本批不引入日历组件依赖）：保留本地草稿，
 * 草稿值完整可解析（`datetimeLocalToIso` 非空）时立即提交、失焦时提交剩余草稿
 * （含清空）。原生框逐段敲时间时中间值为空串——若直接受控于 URL，半截输入会被
 * 回灌的空值冲掉、正在敲的段丢失，所以「完整才提交」而非每次按键都写 URL。
 * 外部改动（重置、前进/后退）经 `committedRef` 同步回草稿，规则同文本框。
 * ISO 转换与半开区间语义在页面层用 `datetimeLocalToIso` 处理。
 */
export function DateTimeFilterInput({
  value,
  'aria-label': ariaLabel,
  onCommit,
  className,
}: DateTimeFilterInputProps) {
  const [draft, setDraft] = useState(value)
  const committedRef = useRef(value)

  // URL → 草稿：只在「URL 被外部改动」时回灌，不打断正在输入的用户
  useEffect(() => {
    if (value === committedRef.current) return
    committedRef.current = value
    setDraft(value)
  }, [value])

  const commit = (next: string) => {
    committedRef.current = next
    onCommit(next)
  }

  return (
    <Input
      type='datetime-local'
      value={draft}
      aria-label={ariaLabel}
      onChange={(event) => {
        const next = event.target.value
        setDraft(next)
        if (datetimeLocalToIso(next) !== undefined) commit(next)
      }}
      onBlur={() => {
        if (draft !== committedRef.current) commit(draft)
      }}
      className={cn('w-full', className)}
    />
  )
}
