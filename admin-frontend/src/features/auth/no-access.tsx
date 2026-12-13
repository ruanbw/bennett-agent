import { useState } from 'react'
import { Loader2, ShieldX } from 'lucide-react'
import { useSignOut } from '@/lib/use-sign-out'
import { Button } from '@/components/ui/button'

/**
 * 已登录但角色不够。
 *
 * 明确说明「账号没问题，是权限不够」，并给登出入口——管理后台只有这一个账号视角，
 * 没有「切回用户端」的路径可提供。这里的登出是真实登出（删服务端会话），
 * 不是把用户踢回登录页造成「已经退出」的错觉。
 */
export function NoAccess() {
  const signOut = useSignOut()
  const [pending, setPending] = useState(false)

  return (
    <div className='flex min-h-svh w-screen items-center justify-center bg-background px-4'>
      <div className='w-full max-w-sm text-center'>
        <ShieldX
          className='mx-auto mb-3 size-12 text-muted-foreground'
          aria-hidden='true'
        />
        <h1 className='text-xl font-semibold tracking-tight'>
          没有管理后台权限
        </h1>
        <p className='mt-2 text-sm text-muted-foreground'>
          当前账号不是管理员或超级管理员。
          <br />
          如需权限，请联系超级管理员在「用户管理」中授予。
        </p>
        <Button
          variant='outline'
          className='mt-6'
          disabled={pending}
          onClick={async () => {
            setPending(true)
            try {
              await signOut()
            } finally {
              setPending(false)
            }
          }}
        >
          {pending ? <Loader2 className='animate-spin' /> : null}
          登出
        </Button>
      </div>
    </div>
  )
}
