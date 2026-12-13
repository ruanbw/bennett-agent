import { useState } from 'react'
import { Loader2 } from 'lucide-react'
import {
  ROLE_LABELS,
  createUser,
  describeFailure,
  type AdminUser,
  type SettableRole,
} from '@/lib/admin'
import { Alert, AlertDescription } from '@/components/ui/alert'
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
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from '@/components/ui/select'

/** 与后端 `UserManager.validate_password` 的下限对齐（`MIN_PASSWORD_LENGTH`）。 */
const MIN_PASSWORD_LENGTH = 12

export interface CreateUserDialogProps {
  open: boolean
  onOpenChange: (open: boolean) => void
  /** 操作者有权创建的档位（由 `creatableRoles` 按当前登录角色算出）；空列表时不应渲染入口按钮。 */
  roles: SettableRole[]
  onCreated: (user: AdminUser) => void
}

/**
 * 管理员建号弹窗（仅 superadmin 可见入口，与后端守卫同级）。
 *
 * 表单放在 `DialogContent` 里、子组件持有草稿：Radix 关闭时卸载内容，每次打开都是
 * 新草稿，不用 effect 手动 reset（与提供商弹窗同一取舍）。校验只做「能不能提交」的
 * 易用性拦截（邮箱非空、密码长度到下限），真正的裁决在后端（邮箱格式/唯一、密码强度、
 * 角色等级），失败原因由后端 detail 原样显示在弹窗内，不关窗、不丢已填内容。
 */
export function CreateUserDialog({
  open,
  onOpenChange,
  roles,
  onCreated,
}: CreateUserDialogProps) {
  return (
    <Dialog open={open} onOpenChange={onOpenChange}>
      <DialogContent className='sm:max-w-md'>
        <DialogHeader>
          <DialogTitle>新建用户</DialogTitle>
          <DialogDescription>
            填写邮箱与初始密码，并选择角色。新建账号可以直接登录，无需再走注册流程。
          </DialogDescription>
        </DialogHeader>
        <CreateUserForm
          roles={roles}
          onCreated={onCreated}
          onClose={() => onOpenChange(false)}
        />
      </DialogContent>
    </Dialog>
  )
}

function CreateUserForm({
  roles,
  onCreated,
  onClose,
}: {
  roles: SettableRole[]
  onCreated: (user: AdminUser) => void
  onClose: () => void
}) {
  const [email, setEmail] = useState('')
  const [password, setPassword] = useState('')
  const [role, setRole] = useState<SettableRole>(roles[0] ?? 'user')
  const [submitting, setSubmitting] = useState(false)
  const [error, setError] = useState<string | null>(null)

  const canSubmit =
    !submitting &&
    roles.length > 0 &&
    email.trim() !== '' &&
    password.length >= MIN_PASSWORD_LENGTH

  const handleSubmit = async () => {
    if (!canSubmit) return
    setSubmitting(true)
    setError(null)
    try {
      const created = await createUser({ email: email.trim(), password, role })
      onCreated(created)
      onClose()
    } catch (submitError) {
      // 409（邮箱已注册）/ 400（密码不合规）都由后端 detail 说明，保留表单让管理员改了重试
      setError(describeFailure(submitError))
    } finally {
      setSubmitting(false)
    }
  }

  return (
    <form
      className='flex flex-col gap-4'
      onSubmit={(event) => {
        event.preventDefault()
        void handleSubmit()
      }}
    >
      <div className='flex flex-col gap-1.5'>
        <Label htmlFor='create-user-email'>邮箱</Label>
        <Input
          id='create-user-email'
          type='email'
          autoComplete='off'
          placeholder='name@example.com'
          value={email}
          disabled={submitting}
          onChange={(event) => setEmail(event.target.value)}
        />
      </div>

      <div className='flex flex-col gap-1.5'>
        <Label htmlFor='create-user-password'>初始密码</Label>
        <Input
          id='create-user-password'
          type='password'
          autoComplete='new-password'
          value={password}
          disabled={submitting}
          onChange={(event) => setPassword(event.target.value)}
        />
        <p className='text-xs text-muted-foreground'>
          至少 {MIN_PASSWORD_LENGTH} 个字符，不超过 128
          个字符；把初始密码通过安全渠道告知该用户。
        </p>
      </div>

      <div className='flex flex-col gap-1.5'>
        <Label htmlFor='create-user-role'>角色</Label>
        <Select
          value={role}
          disabled={submitting}
          onValueChange={(value) => setRole(value as SettableRole)}
        >
          <SelectTrigger
            id='create-user-role'
            className='w-full'
            aria-label='新建用户的角色'
          >
            <SelectValue />
          </SelectTrigger>
          <SelectContent>
            {roles.map((candidate) => (
              <SelectItem key={candidate} value={candidate}>
                {ROLE_LABELS[candidate] ?? candidate}
              </SelectItem>
            ))}
          </SelectContent>
        </Select>
        <p className='text-xs text-muted-foreground'>
          超级管理员只能经运维通道（`scripts/seed_admin.py`）授予，页面上无法新建。
        </p>
      </div>

      {error ? (
        <Alert variant='destructive'>
          <AlertDescription>{error}</AlertDescription>
        </Alert>
      ) : null}

      <DialogFooter>
        <Button
          type='button'
          variant='outline'
          onClick={onClose}
          disabled={submitting}
        >
          取消
        </Button>
        <Button type='submit' disabled={!canSubmit}>
          {submitting ? (
            <Loader2 className='size-3.5 animate-spin' aria-hidden='true' />
          ) : null}
          创建用户
        </Button>
      </DialogFooter>
    </form>
  )
}
