import { useState } from 'react'
import { KeyRound, Loader2, RotateCcw, Save } from 'lucide-react'
import { type AdminSystemConfigItem } from '@/lib/admin'
import { cn } from '@/lib/utils'
import { Badge } from '@/components/ui/badge'
import { Button } from '@/components/ui/button'
import { Input } from '@/components/ui/input'
import { Label } from '@/components/ui/label'
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from '@/components/ui/select'
import { Switch } from '@/components/ui/switch'
import {
  Tooltip,
  TooltipContent,
  TooltipTrigger,
} from '@/components/ui/tooltip'
import { ConfirmDialog } from '@/components/confirm-dialog'
import {
  configDraftFromItem,
  configRiskNote,
  describeConfigHint,
  describeConfigPlaceholder,
  describeConfigRange,
  describeConfigSource,
  parseConfigDraft,
} from '../lib/config-value'
import { SecretConfigDialog } from './secret-config-dialog'

export interface ConfigItemCardProps {
  item: AdminSystemConfigItem
  /** 有任一项正在写（页面级）：同一时间只允许一个配置项落库。 */
  busy: boolean
  /** 保存并原地替换；返回是否成功（失败文案由调用方 toast）。 */
  onSave: (
    item: AdminSystemConfigItem,
    value: string | number | boolean
  ) => Promise<boolean>
  /** 恢复默认；返回是否成功。 */
  onReset: (item: AdminSystemConfigItem) => Promise<boolean>
  /**
   * 只读：安全组仅 superadmin 可写（后端已 403）。这里禁用输入与保存，
   * 并在卡片上说明原因，避免管理员点了保存才发现没权限。
   */
  readOnly?: boolean
}

/** 待确认的一次写入：`caution` 项在落库前要先过确认框。 */
type PendingConfirm = {
  value: string | number | boolean
  /** 写进确认文案里的取值（布尔翻成「开启 / 关闭」）。 */
  label: string
}

/**
 * 一个配置项 = 一行卡片式表单项。
 *
 * ## 为什么只有布尔项是「改动即保存」
 *
 * 布尔只有两个状态，点一下就是一个完整的意图。数字/枚举/文本则不同：`600` 敲到一半是
 * `6`、`0`，失焦即存会把中间态写进库里（限流从 30 变成 6 这类事故不会报错）。所以它们
 * 走显式「保存」，草稿留在组件里，校验不通过连请求都不发。
 *
 * ## 为什么用「服务端版本当 key」而不是 effect 同步草稿
 *
 * 保存成功、别处重取、恢复默认都会送来一个新的 item。父组件拿 `updated_at` + 当前值当
 * `key` 重挂载这一行，草稿随之退回服务端真值——不需要在组件里写「props → state」的同步
 * effect，那类 effect 会在打字途中把用户输入冲掉，而且很难说清「什么时候才该冲」。
 */
export function ConfigItemCard({
  item,
  busy,
  onSave,
  onReset,
  readOnly = false,
}: ConfigItemCardProps) {
  const [draft, setDraft] = useState(() => configDraftFromItem(item))
  const [error, setError] = useState<string | null>(null)
  const [pending, setPending] = useState(false)
  const [pendingConfirm, setPendingConfirm] = useState<PendingConfirm | null>(
    null
  )
  const [secretOpen, setSecretOpen] = useState(false)

  const disabled = pending || busy || readOnly
  const dirty = draft !== configDraftFromItem(item)
  const controlId = `system-config-${item.key}`
  const hintId = `${controlId}-hint`

  /** 真正落库；成功后不做本地善后——返回的 item 会替换缓存并让这一行重挂载。 */
  const commit = async (value: string | number | boolean) => {
    setPending(true)
    try {
      const ok = await onSave(item, value)
      if (ok) setError(null)
    } finally {
      setPending(false)
    }
  }

  /**
   * 落库前的分流：`caution` 项先弹确认。
   *
   * 确认框放在这一层而不是页面级，是因为文案要带这一项的 key 与取值（见 `configRiskNote`），
   * 只有这一行知道自己要改成什么。
   */
  const stageSave = (value: string | number | boolean) => {
    if (item.risk === 'caution') {
      setPendingConfirm({
        value,
        label:
          typeof value === 'boolean'
            ? value
              ? '开启'
              : '关闭'
            : String(value),
      })
      return
    }
    void commit(value)
  }

  /** 「保存」按钮 / 输入框回车：先校验草稿，再决定是确认还是直接写。 */
  const requestSave = () => {
    const parsed = parseConfigDraft(item, draft)
    if (!parsed.ok) {
      setError(parsed.message)
      return
    }
    setError(null)
    stageSave(parsed.value)
  }

  const handleReset = async () => {
    setPending(true)
    try {
      await onReset(item)
    } finally {
      setPending(false)
    }
  }

  const range = describeConfigRange(item)
  // 只有 csv 需要一句常驻说明（分隔符）；枚举的下拉本身已经说明了怎么选
  const hint = error ?? range ?? describeConfigHint(item)

  const control = (() => {
    switch (item.kind) {
      case 'bool':
        return (
          <div className='flex items-center justify-between gap-2 sm:justify-end'>
            <span className='text-xs text-muted-foreground sm:hidden'>
              {item.value === true ? '已开启' : '已关闭'}
            </span>
            <Switch
              id={controlId}
              checked={item.value === true}
              onCheckedChange={stageSave}
              disabled={disabled}
              aria-label={item.label}
            />
          </div>
        )

      case 'enum':
        // 后端没给 choices 时不给下拉：一个空下拉看起来像「没有可选项」，而不是「后端漏了」
        if (!item.choices || item.choices.length === 0) {
          return (
            <Input
              id={controlId}
              value={draft}
              onChange={(event) => setDraft(event.target.value)}
              onKeyDown={(event) => {
                if (event.key === 'Enter') requestSave()
              }}
              disabled={disabled}
              spellCheck={false}
              autoComplete='off'
              aria-invalid={error !== null}
              className='font-mono'
            />
          )
        }
        return (
          <Select
            value={draft || undefined}
            onValueChange={setDraft}
            disabled={disabled}
          >
            <SelectTrigger
              id={controlId}
              className='w-full'
              aria-label={item.label}
            >
              <SelectValue placeholder='选择取值' />
            </SelectTrigger>
            <SelectContent>
              {item.choices.map((choice) => (
                <SelectItem key={choice} value={choice}>
                  {choice}
                </SelectItem>
              ))}
            </SelectContent>
          </Select>
        )

      case 'int':
      case 'float':
        return (
          <Input
            id={controlId}
            type='number'
            inputMode={item.kind === 'int' ? 'numeric' : 'decimal'}
            step={item.kind === 'int' ? 1 : 'any'}
            min={item.minimum ?? undefined}
            max={item.maximum ?? undefined}
            value={draft}
            onChange={(event) => setDraft(event.target.value)}
            onKeyDown={(event) => {
              if (event.key === 'Enter') requestSave()
            }}
            disabled={disabled}
            aria-invalid={error !== null}
            aria-describedby={hint ? hintId : undefined}
            className='font-mono'
          />
        )

      case 'secret':
        return (
          <div className='flex items-center gap-2'>
            <span
              className={cn(
                'min-w-0 flex-1 truncate font-mono text-sm',
                item.value_hint ? '' : 'text-muted-foreground'
              )}
            >
              {item.value_hint ?? '未配置'}
            </span>
            <Button
              // id 挂在按钮上：机密项没有输入框可关联，点左侧标签直接打开弹窗才顺手
              id={controlId}
              type='button'
              variant='outline'
              size='sm'
              onClick={() => setSecretOpen(true)}
              disabled={disabled}
              className='gap-1.5'
            >
              <KeyRound className='size-3.5' aria-hidden='true' />
              更新
            </Button>
          </div>
        )

      case 'csv':
      case 'str':
      default:
        return (
          <Input
            id={controlId}
            value={draft}
            onChange={(event) => setDraft(event.target.value)}
            onKeyDown={(event) => {
              if (event.key === 'Enter') requestSave()
            }}
            disabled={disabled}
            placeholder={describeConfigPlaceholder(item)}
            spellCheck={false}
            autoComplete='off'
            aria-invalid={error !== null}
            aria-describedby={hint ? hintId : undefined}
            className={cn(item.kind === 'csv' && 'font-mono')}
          />
        )
    }
  })()

  return (
    <div className='flex flex-col gap-3 px-4 py-4 sm:flex-row sm:items-start sm:gap-6'>
      <div className='min-w-0 flex-1 space-y-1'>
        <div className='flex flex-wrap items-center gap-2'>
          <Label htmlFor={controlId} className='text-sm font-medium'>
            {item.label}
          </Label>

          <Tooltip>
            <TooltipTrigger asChild>
              <Badge
                variant={item.is_overridden ? 'default' : 'secondary'}
                className='font-normal'
              >
                {item.is_overridden ? '已自定义' : '默认值'}
              </Badge>
            </TooltipTrigger>
            <TooltipContent className='max-w-72'>
              {describeConfigSource(item)}
            </TooltipContent>
          </Tooltip>

          {item.restart_required && (
            <Badge
              variant='outline'
              className='font-normal text-amber-600 dark:text-amber-400'
            >
              需重启生效
            </Badge>
          )}
        </div>

        <p className='text-xs text-muted-foreground'>{item.help}</p>
        {readOnly && (
          <p className='text-xs text-amber-600 dark:text-amber-400'>
            安全与权限配置仅超级管理员可修改。
          </p>
        )}
        {/* 环境变量名给运维对照 `.env` 与日志，不需要他再去翻代码 */}
        <code className='block truncate font-mono text-xs text-muted-foreground/70'>
          {item.key}
        </code>
      </div>

      <div className='flex w-full shrink-0 flex-col gap-1.5 sm:w-72'>
        {control}

        {hint && (
          <p
            id={hintId}
            role={error ? 'alert' : undefined}
            className={cn(
              'text-xs',
              error ? 'text-destructive' : 'text-muted-foreground'
            )}
          >
            {hint}
          </p>
        )}

        <div className='flex flex-wrap items-center gap-2'>
          {/* 布尔项与机密项各自有「点一下就写」的入口，不再重复一个保存按钮 */}
          {item.kind !== 'bool' && item.kind !== 'secret' && (
            <Button
              type='button'
              size='sm'
              onClick={requestSave}
              disabled={disabled || !dirty}
              className='gap-1.5'
            >
              {pending ? (
                <Loader2 className='size-3.5 animate-spin' aria-hidden='true' />
              ) : (
                <Save className='size-3.5' aria-hidden='true' />
              )}
              保存
            </Button>
          )}

          <Button
            type='button'
            variant='ghost'
            size='sm'
            onClick={() => void handleReset()}
            // 没有覆盖记录时恢复默认是空操作：禁用比报一个 404/400 更诚实
            disabled={disabled || !item.is_overridden}
            title={item.is_overridden ? undefined : '当前就是默认值'}
            className='gap-1.5 text-muted-foreground'
          >
            <RotateCcw className='size-3.5' aria-hidden='true' />
            恢复默认
          </Button>
        </div>
      </div>

      <SecretConfigDialog
        item={item}
        open={secretOpen}
        onOpenChange={setSecretOpen}
        // 机密项直连保存、不再叠一层风险确认：写入前已经过它自己的弹窗，而文案里也写明
        // 了「保存后只显示掩码」。真在它上面再加一个 AlertDialog，就是两层弹窗套娃。
        onSubmit={(value) => onSave(item, value)}
      />

      <ConfirmDialog
        open={pendingConfirm !== null}
        onOpenChange={(open) => {
          if (!open) setPendingConfirm(null)
        }}
        title='确认修改这一项？'
        desc={pendingConfirm ? configRiskNote(item, pendingConfirm.label) : ''}
        cancelBtnText='取消'
        confirmText='确认修改'
        destructive
        isLoading={pending}
        handleConfirm={() => {
          const target = pendingConfirm
          setPendingConfirm(null)
          if (target) void commit(target.value)
        }}
      />
    </div>
  )
}
