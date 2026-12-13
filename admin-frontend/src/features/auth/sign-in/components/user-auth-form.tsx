import { useState } from 'react'
import { z } from 'zod'
import { useForm } from 'react-hook-form'
import { zodResolver } from '@hookform/resolvers/zod'
import { useQueryClient } from '@tanstack/react-query'
import { useRouter } from '@tanstack/react-router'
import { AlertCircle, Loader2, LogIn } from 'lucide-react'
import { toast } from 'sonner'
import { authKeys, login, verifyMfa, type AuthUser } from '@/lib/auth'
import { safeRedirectPath } from '@/lib/auth-redirect'
import { isTotpCodeComplete, sanitizeTotpCode } from '@/lib/mfa'
import { Alert, AlertDescription } from '@/components/ui/alert'
import { Button } from '@/components/ui/button'
import {
  Form,
  FormControl,
  FormField,
  FormItem,
  FormLabel,
  FormMessage,
} from '@/components/ui/form'
import { Input } from '@/components/ui/input'
import { Label } from '@/components/ui/label'
import { PasswordInput } from '@/components/password-input'

const formSchema = z.object({
  email: z.email({
    error: (issue) => (issue.input === '' ? '请输入邮箱' : '邮箱格式不正确'),
  }),
  password: z.string().min(1, '请输入密码'),
})

type FormValues = z.infer<typeof formSchema>

interface UserAuthFormProps extends React.HTMLAttributes<HTMLFormElement> {
  redirectTo?: string
}

export function UserAuthForm({
  className,
  redirectTo,
  ...props
}: UserAuthFormProps) {
  const [isLoading, setIsLoading] = useState(false)
  const [error, setError] = useState<string | null>(null)
  /** 非空表示密码已通过、停在第二步：此时还没有会话，只等六位验证码。 */
  const [mfaToken, setMfaToken] = useState<string | null>(null)
  const [mfaCode, setMfaCode] = useState('')
  const queryClient = useQueryClient()
  const router = useRouter()

  const form = useForm<FormValues>({
    resolver: zodResolver(formSchema),
    defaultValues: { email: '', password: '' },
  })

  /**
   * 直登与第二步共用的收尾：写登录态缓存、提示并跳转。
   *
   * 守卫与面板共用同一份「现在是谁」的查询结果，登录成功要立刻写进去，
   * 否则会先带着「未登录」的缓存被守卫弹回登录页。
   */
  function completeSignIn(user: AuthUser) {
    queryClient.setQueryData(authKeys.me, user)
    toast.success('登录成功')
    // redirect 来自地址栏，已过白名单校验（只接受同源绝对路径）
    router.history.push(safeRedirectPath(redirectTo))
  }

  async function onSubmit(data: FormValues) {
    setIsLoading(true)
    setError(null)

    const attempt = await login(data.email, data.password)
    if (!attempt.ok) {
      setError(attempt.message)
      setIsLoading(false)
      return
    }

    // 已启用两步验证：还没有会话 cookie，留在本页切到验证码步骤
    if ('mfaRequired' in attempt) {
      setMfaToken(attempt.mfaToken)
      setMfaCode('')
      setIsLoading(false)
      return
    }

    completeSignIn(attempt.user)
    setIsLoading(false)
  }

  async function onSubmitMfa(event: React.FormEvent<HTMLFormElement>) {
    event.preventDefault()
    if (!mfaToken || isLoading || !isTotpCodeComplete(mfaCode)) return

    setIsLoading(true)
    setError(null)

    const result = await verifyMfa(mfaToken, mfaCode)
    if (!result.ok) {
      // 码错/令牌过期留在第二步原地重试；密码已经验过，不必回第一步
      setError(result.message)
      setIsLoading(false)
      return
    }

    completeSignIn(result.user)
    setIsLoading(false)
  }

  /** 放弃第二步回密码表单：半程令牌一旦丢弃就只能从头登录。 */
  function backToCredentials() {
    setMfaToken(null)
    setMfaCode('')
    setError(null)
  }

  // 登录第二步：密码已验过（凭半程令牌），本页只收六位验证码。
  // 失败留在本页原地改码重试；「返回重新登录」才丢弃半程令牌回第一步。
  if (mfaToken) {
    return (
      <form
        onSubmit={onSubmitMfa}
        className={`grid gap-3 ${className ?? ''}`}
        {...props}
      >
        {error ? (
          <Alert variant='destructive'>
            <AlertCircle />
            <AlertDescription>{error}</AlertDescription>
          </Alert>
        ) : null}

        <div className='grid gap-2'>
          <Label htmlFor='mfa-code'>验证码</Label>
          <Input
            id='mfa-code'
            inputMode='numeric'
            autoComplete='one-time-code'
            maxLength={6}
            autoFocus
            placeholder='六位验证码'
            value={mfaCode}
            onChange={(event) =>
              setMfaCode(sanitizeTotpCode(event.target.value))
            }
            aria-describedby='mfa-code-hint'
          />
          <p id='mfa-code-hint' className='text-xs text-muted-foreground'>
            打开验证器 App，输入当前显示的六位验证码。
          </p>
        </div>

        <Button
          className='mt-2'
          disabled={isLoading || !isTotpCodeComplete(mfaCode)}
        >
          {isLoading ? <Loader2 className='animate-spin' /> : <LogIn />}
          验证并登录
        </Button>
        <Button
          type='button'
          variant='ghost'
          disabled={isLoading}
          onClick={backToCredentials}
        >
          返回重新登录
        </Button>
      </form>
    )
  }

  return (
    <Form {...form}>
      <form
        onSubmit={form.handleSubmit(onSubmit)}
        className={`grid gap-3 ${className ?? ''}`}
        {...props}
      >
        {error ? (
          <Alert variant='destructive'>
            <AlertCircle />
            <AlertDescription>{error}</AlertDescription>
          </Alert>
        ) : null}

        <FormField
          control={form.control}
          name='email'
          render={({ field }) => (
            <FormItem>
              <FormLabel>邮箱</FormLabel>
              <FormControl>
                <Input
                  placeholder='name@example.com'
                  autoComplete='username'
                  {...field}
                />
              </FormControl>
              <FormMessage />
            </FormItem>
          )}
        />
        <FormField
          control={form.control}
          name='password'
          render={({ field }) => (
            <FormItem>
              <FormLabel>密码</FormLabel>
              <FormControl>
                <PasswordInput
                  placeholder='********'
                  autoComplete='current-password'
                  {...field}
                />
              </FormControl>
              <FormMessage />
            </FormItem>
          )}
        />
        <Button className='mt-2' disabled={isLoading}>
          {isLoading ? <Loader2 className='animate-spin' /> : <LogIn />}
          登录
        </Button>
      </form>
    </Form>
  )
}
