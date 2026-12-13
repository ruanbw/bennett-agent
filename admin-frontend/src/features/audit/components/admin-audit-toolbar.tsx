import { useState } from 'react'
import { X } from 'lucide-react'
import { Button } from '@/components/ui/button'
import {
  DateTimeFilterInput,
  DebouncedFilterInput,
} from './audit-filter-fields'

type AdminAuditToolbarProps = {
  /** 已进 URL 的筛选值。 */
  action: string
  targetType: string
  start: string
  end: string
  onActionChange: (value: string) => void
  onTargetTypeChange: (value: string) => void
  onStartChange: (value: string) => void
  onEndChange: (value: string) => void
  onReset: () => void
}

/**
 * 管理审计筛选条：动作/目标类型文本框（防抖提交）+ 时间窗（`start` 含、`end` 不含，
 * 与后端半开区间一致，标签里写明「结束（不含）」免得排查时以为漏了临界那一条）。
 * 操作者筛选（`actor_user_id`）本批不放控件——数据层参数已留位、UUID 文本框
 * 输错会吃 422，界面先只做任务列明的三组筛选。
 */
export function AdminAuditToolbar({
  action,
  targetType,
  start,
  end,
  onActionChange,
  onTargetTypeChange,
  onStartChange,
  onEndChange,
  onReset,
}: AdminAuditToolbarProps) {
  // 重置靠改 key 重挂文本框：草稿与待提交计时器一起消失，不会把刚清掉的词再提交回去。
  const [resetCounter, setResetCounter] = useState(0)

  const canReset =
    action !== '' || targetType !== '' || start !== '' || end !== ''

  const handleReset = () => {
    setResetCounter((count) => count + 1)
    onReset()
  }

  return (
    <div className='flex flex-wrap items-center gap-2'>
      <div className='w-full min-w-44 sm:w-52'>
        <DebouncedFilterInput
          key={`action-${resetCounter}`}
          value={action}
          placeholder='动作，如 user.ban'
          aria-label='按动作筛选审计记录'
          onCommit={onActionChange}
        />
      </div>
      <div className='w-full min-w-44 sm:w-52'>
        <DebouncedFilterInput
          key={`target-type-${resetCounter}`}
          value={targetType}
          placeholder='目标类型，如 user'
          aria-label='按目标类型筛选审计记录'
          onCommit={onTargetTypeChange}
        />
      </div>
      <div className='w-full min-w-52 sm:w-60'>
        <DateTimeFilterInput
          value={start}
          aria-label='审计开始时间（含）'
          onCommit={onStartChange}
        />
      </div>
      <div className='w-full min-w-52 sm:w-60'>
        <DateTimeFilterInput
          value={end}
          aria-label='审计结束时间（不含）'
          onCommit={onEndChange}
        />
      </div>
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
    </div>
  )
}
