import { useState } from 'react'
import { X } from 'lucide-react'
import type { ToolApprovalSource } from '@/lib/admin'
import { Button } from '@/components/ui/button'
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from '@/components/ui/select'
import {
  APPROVAL_SOURCE_FILTER_VALUES,
  approvalSourceLabel,
} from '../lib/audit-format'
import {
  DateTimeFilterInput,
  DebouncedFilterInput,
} from './audit-filter-fields'

type ToolAuditToolbarProps = {
  /** 已进 URL 的筛选值；`approvalSource` 空串 = 不筛选。 */
  userId: string
  toolName: string
  approvalSource: ToolApprovalSource | ''
  createdFrom: string
  createdTo: string
  onUserIdChange: (value: string) => void
  onToolNameChange: (value: string) => void
  onApprovalSourceChange: (value: ToolApprovalSource | '') => void
  onCreatedFromChange: (value: string) => void
  onCreatedToChange: (value: string) => void
  onReset: () => void
}

/**
 * 工具审计筛选条：用户 id / 工具名文本框（防抖）、审批来源下拉（取值集与后端
 * pattern 一致，拼错进不了界面）、创建时间窗（`created_from` 含、`created_to` 不含）。
 * 用户 id 输错非 UUID 时后端回 422，页面错误块会把原因显示出来，属预期行为。
 */
export function ToolAuditToolbar({
  userId,
  toolName,
  approvalSource,
  createdFrom,
  createdTo,
  onUserIdChange,
  onToolNameChange,
  onApprovalSourceChange,
  onCreatedFromChange,
  onCreatedToChange,
  onReset,
}: ToolAuditToolbarProps) {
  // 与管理审计工具条同一重置办法：改 key 重挂文本框，草稿与计时器一起清掉。
  const [resetCounter, setResetCounter] = useState(0)

  const canReset =
    userId !== '' ||
    toolName !== '' ||
    approvalSource !== '' ||
    createdFrom !== '' ||
    createdTo !== ''

  const handleReset = () => {
    setResetCounter((count) => count + 1)
    onReset()
  }

  return (
    <div className='flex flex-wrap items-center gap-2'>
      <div className='w-full min-w-44 sm:w-52'>
        <DebouncedFilterInput
          key={`user-id-${resetCounter}`}
          value={userId}
          placeholder='用户 ID（UUID）'
          aria-label='按用户 ID 筛选工具审计'
          onCommit={onUserIdChange}
        />
      </div>
      <div className='w-full min-w-44 sm:w-52'>
        <DebouncedFilterInput
          key={`tool-name-${resetCounter}`}
          value={toolName}
          placeholder='工具名，如 tavily_search'
          aria-label='按工具名筛选工具审计'
          onCommit={onToolNameChange}
        />
      </div>
      <Select
        value={approvalSource === '' ? 'all' : approvalSource}
        onValueChange={(value) =>
          onApprovalSourceChange(
            value === 'all' ? '' : (value as ToolApprovalSource)
          )
        }
      >
        <SelectTrigger size='sm' className='w-44' aria-label='按审批来源筛选'>
          <SelectValue />
        </SelectTrigger>
        <SelectContent>
          <SelectItem value='all'>全部来源</SelectItem>
          {APPROVAL_SOURCE_FILTER_VALUES.map((source) => (
            <SelectItem key={source} value={source}>
              {approvalSourceLabel(source)}（{source}）
            </SelectItem>
          ))}
        </SelectContent>
      </Select>
      <div className='w-full min-w-52 sm:w-60'>
        <DateTimeFilterInput
          value={createdFrom}
          aria-label='创建时间下界（含）'
          onCommit={onCreatedFromChange}
        />
      </div>
      <div className='w-full min-w-52 sm:w-60'>
        <DateTimeFilterInput
          value={createdTo}
          aria-label='创建时间上界（不含）'
          onCommit={onCreatedToChange}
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
