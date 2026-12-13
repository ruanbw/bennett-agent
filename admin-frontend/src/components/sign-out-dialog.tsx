import { useState } from 'react'

import { useSignOut } from '@/lib/use-sign-out'
import { ConfirmDialog } from '@/components/confirm-dialog'

interface SignOutDialogProps {
  open: boolean
  onOpenChange: (open: boolean) => void
}

export function SignOutDialog({ open, onOpenChange }: SignOutDialogProps) {
  const signOut = useSignOut()
  const [pending, setPending] = useState(false)

  const handleSignOut = () => {
    setPending(true)
    void signOut().finally(() => {
      setPending(false)
      onOpenChange(false)
    })
  }

  return (
    <ConfirmDialog
      open={open}
      onOpenChange={onOpenChange}
      title='退出登录'
      desc='确认退出？退出会删除服务端会话，下次进入需要重新输入密码。'
      cancelBtnText='取消'
      confirmText='退出登录'
      isLoading={pending}
      destructive
      handleConfirm={handleSignOut}
      className='sm:max-w-sm'
    />
  )
}
