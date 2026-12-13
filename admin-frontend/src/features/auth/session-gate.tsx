import { useRouter } from '@tanstack/react-router'
import { Loader2, ShieldAlert } from 'lucide-react'
import { describeConnectionError } from '@/lib/auth'
import { Button } from '@/components/ui/button'

/** 探测登录态期间的占位：必须与登录页同构（满屏居中）。 */
export function SessionPending() {
  return (
    <div className='flex min-h-svh w-full items-center justify-center bg-background'>
      <Loader2
        className='size-6 animate-spin text-muted-foreground'
        aria-label='加载中'
      />
    </div>
  )
}

/** `/me` 探测失败（网络/超时/5xx）：给重试，而不是当成未登录。 */
export function SessionError({ error }: { error: unknown }) {
  const router = useRouter()

  return (
    <div className='flex min-h-svh w-full items-center justify-center bg-background px-4'>
      <div className='w-full max-w-sm text-center'>
        <ShieldAlert
          className='mx-auto mb-3 size-12 text-muted-foreground'
          aria-hidden='true'
        />
        <h1 className='text-xl font-semibold tracking-tight'>
          无法确认登录状态
        </h1>
        <p className='mt-2 text-sm text-muted-foreground'>
          {describeConnectionError(error)}
        </p>
        <Button className='mt-6' onClick={() => void router.invalidate()}>
          重试
        </Button>
      </div>
    </div>
  )
}
