import { useState } from 'react'
import { Loader2 } from 'lucide-react'
import { type AdminSystemConfigItem } from '@/lib/admin'
import { Button } from '@/components/ui/button'
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from '@/components/ui/dialog'
import { Input } from '@/components/ui/input'
import { Label } from '@/components/ui/label'
import { parseConfigDraft } from '../lib/config-value'

export interface SecretConfigDialogProps {
  item: AdminSystemConfigItem
  open: boolean
  onOpenChange: (open: boolean) => void
  /** 提交新值；返回是否成功（失败的原因由调用方 toast 出来）。 */
  onSubmit: (value: string) => Promise<boolean>
}

/**
 * 机密项的写入弹窗。
 *
 * 明文只在这个输入框里存在一次：保存后目录接口只会回一份掩码（`value_hint`），界面上
 * 也不再提供「查看明文」——密钥一旦可回读，它就等于存在浏览器和日志里了。所以当前值不
 * 预填（预填就必须先把明文取回来），只能整份替换。
 */
export function SecretConfigDialog({
  item,
  open,
  onOpenChange,
  onSubmit,
}: SecretConfigDialogProps) {
  const [value, setValue] = useState('')
  const [error, setError] = useState<string | null>(null)
  const [pending, setPending] = useState(false)

  const close = (next: boolean) => {
    // 关闭即丢弃：留着上一轮的明文，下次打开时会被误当成当前值提交
    if (!next) {
      setValue('')
      setError(null)
    }
    onOpenChange(next)
  }

  const submit = async () => {
    const parsed = parseConfigDraft(item, value)
    if (!parsed.ok) {
      setError(parsed.message)
      return
    }

    setError(null)
    setPending(true)
    try {
      const ok = await onSubmit(String(parsed.value))
      if (ok) close(false)
    } finally {
      setPending(false)
    }
  }

  return (
    <Dialog open={open} onOpenChange={close}>
      <DialogContent>
        <DialogHeader className='text-start'>
          <DialogTitle>更新「{item.label}」</DialogTitle>
          <DialogDescription asChild>
            <div className='space-y-1 text-sm text-muted-foreground'>
              <p>
                当前值：
                <span className='font-mono'>{item.value_hint ?? '未配置'}</span>
              </p>
              <p>
                保存后只显示掩码，明文不会再出现在界面上；要改错只能重新填写一次。
              </p>
            </div>
          </DialogDescription>
        </DialogHeader>

        <div className='space-y-2'>
          <Label htmlFor={`secret-${item.key}`}>新的值</Label>
          <Input
            id={`secret-${item.key}`}
            type='password'
            value={value}
            onChange={(event) => setValue(event.target.value)}
            onKeyDown={(event) => {
              // 密钥是粘贴进来的多：回车即提交，省得到处找按钮
              if (event.key === 'Enter') void submit()
            }}
            placeholder='粘贴完整的密钥'
            autoComplete='new-password'
            spellCheck={false}
            disabled={pending}
            aria-invalid={error !== null}
            className='font-mono'
          />
          {error && (
            <p role='alert' className='text-xs text-destructive'>
              {error}
            </p>
          )}
          <p className='text-xs text-muted-foreground'>{item.help}</p>
        </div>

        <DialogFooter>
          <Button
            type='button'
            variant='outline'
            size='sm'
            onClick={() => close(false)}
            disabled={pending}
          >
            取消
          </Button>
          <Button
            type='button'
            size='sm'
            onClick={() => void submit()}
            disabled={pending}
          >
            {pending && (
              <Loader2 className='size-3.5 animate-spin' aria-hidden='true' />
            )}
            保存
          </Button>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  )
}
