/**
 * 登录 / 注册页。
 *
 * 同一个表单承担两种模式：登录与注册都只需邮箱 + 密码。注册完全开放，但建出来的
 * 账号一律是普通用户（`role=user`），权限只能由超管在后台授予，注册不是提权路径。
 *
 * 注册后 `useAuth` 会再自动登录一次，但这一步**可能**失败（cookie 没被接受、探测超时）。
 * 那时账号其实已经建好了，留在注册模式再点一次只会拿到「该邮箱已注册」，所以这里
 * 切回登录模式。
 */

import { useCallback, useRef, useState, type FormEvent } from 'react';
import { Eye, EyeOff, Loader2, RefreshCw } from 'lucide-react';

import { MIN_PASSWORD_LENGTH, modeAfterRegister, type RegisterOutcome } from '../lib/auth';
import { readAuthFieldState } from '../lib/auth-form';
import { isTotpCodeComplete, sanitizeTotpCode } from '../lib/mfa';
import { BrandMark } from './BrandMark';
import { ThemeSwitcher } from './ThemeSwitcher';
import { Button } from './ui/button';
import { Input } from './ui/input';

type Mode = 'login' | 'register';

export interface LoginPageProps {
  onLogin: (email: string, password: string) => Promise<boolean>;
  /** 返回值区分「注册失败」与「账号已创建但自动登录失败」（见 `RegisterOutcome`）。 */
  onRegister: (email: string, password: string) => Promise<RegisterOutcome>;
  /**
   * 登录第二步的半程令牌（密码已通过、账号启用了两步验证时非空）。
   *
   * 非空（且给了 `onVerifyMfa`）时页面切到验证码步骤而不是密码表单；
   * 没有会话也没有登录态，刷新页面它就消失、回到第一步。缺省即不进入第二步。
   */
  mfaToken?: string | null;
  /** 提交六位验证码完成第二步；成功后由上层切到主界面，本页不需要知道细节。 */
  onVerifyMfa?: (code: string) => Promise<boolean>;
  /** 放弃第二步回到密码步骤（丢弃半程令牌）；缺省时不显示「重新登录」入口。 */
  onCancelMfa?: () => void;
  /** 请求进行中：禁用提交，避免重复提交。 */
  pending: boolean;
  error: string | null;
  onClearError: () => void;
  /**
   * 当前停在登录页的原因是「探测登录态失败」（网络/本地库），而不是服务端明确说未登录。
   *
   * 这两种情况要分开：真正未登录就让用户输密码；只是没探到时，会话 cookie 很可能还
   * 完全有效，让用户重输密码是在拿一次网络抖动换一次重新登录。
   */
  probeFailed?: boolean;
  /**
   * 页面级成功提示（如「密码已重置，请用新密码登录」），与 `error` 的红色告警分开：
   * 用户是完成了重置回来登录，不是出错了。缺省不显示。
   */
  notice?: string | null;
  /** 重新探测登录态；缺省时不显示「重试」（页面在没有 useAuth 的场景下也能渲染）。 */
  onRetryProbe?: () => void;
}

export function LoginPage({
  onLogin,
  onRegister,
  mfaToken = null,
  onVerifyMfa,
  onCancelMfa,
  pending,
  error,
  onClearError,
  probeFailed = false,
  notice = null,
  onRetryProbe,
}: LoginPageProps) {
  const [mode, setMode] = useState<Mode>('login');
  const [email, setEmail] = useState('');
  const [password, setPassword] = useState('');
  const [mfaCode, setMfaCode] = useState('');
  // 密码默认隐藏；切换模式时复位（前一屏看过的密码不该在新表单里继续明文显示）
  const [showPassword, setShowPassword] = useState(false);
  const passwordInputRef = useRef<HTMLInputElement>(null);

  const isRegister = mode === 'register';

  // 密码长度本地先拦一道，免得用户要等一次往返才知道太短；真正的校验在服务端。
  // 字段级状态（哪个框该被标红、要不要挂 describedby）单独推导：服务端错误是对整个
  // 表单的结论，不能顺手把密码框也标成无效。
  const fields = readAuthFieldState({
    mode,
    password,
    error,
    minPasswordLength: MIN_PASSWORD_LENGTH,
  });
  const tooShort = fields.passwordInvalid;
  const canSubmit = email.trim().length > 0 && password.length > 0 && !tooShort && !pending;

  // 第二步只在「有半程令牌且上层给了验证入口」时出现：单独渲染本组件的场景没有它就停在第一步
  const showMfaStep = Boolean(mfaToken) && onVerifyMfa !== undefined;
  const canSubmitMfa = isTotpCodeComplete(mfaCode) && !pending;

  const handleMfaSubmit = useCallback(
    async (event: FormEvent<HTMLFormElement>) => {
      event.preventDefault();
      if (!canSubmitMfa || !onVerifyMfa) return;
      // 验证码只在提交瞬间过手：失败留在本页可原地改码重试（密码已验过，不回第一步）
      await onVerifyMfa(sanitizeTotpCode(mfaCode));
    },
    [canSubmitMfa, mfaCode, onVerifyMfa],
  );

  const handleSubmit = useCallback(
    async (event: FormEvent<HTMLFormElement>) => {
      event.preventDefault();
      if (!canSubmit) return;

      if (!isRegister) {
        await onLogin(email.trim(), password);
        return;
      }

      const outcome = await onRegister(email.trim(), password);
      // 账号已创建时切回登录模式，让用户直接点登录；保留 useAuth 刚设好的提示，
      // 所以不能走 switchMode（它会清错误）。
      setMode(modeAfterRegister(outcome));
    },
    [canSubmit, email, isRegister, onLogin, onRegister, password],
  );

  const switchMode = useCallback(() => {
    setMode((previous) => (previous === 'login' ? 'register' : 'login'));
    setShowPassword(false);
    // 切换模式后上一条错误（如「邮箱已注册」）不再适用，留着会误导
    onClearError();
  }, [onClearError]);

  // 登录第二步：密码已验过（上层持有半程令牌），本页只收六位验证码。
  // 失败留在本页原地重试（错误走既有 role=alert）；「返回重新登录」才丢弃半程令牌回第一步。
  // 验证码经 sanitizeTotpCode 只留数字（最多六位），提交后由上层走 verify 的同一条建立会话路径。
  if (showMfaStep) {
    return (
      <div className="app-shell flex w-screen items-center justify-center bg-background px-4 font-sans text-foreground antialiased">
        <div className="absolute top-4 right-4">
          <ThemeSwitcher />
        </div>

        <div className="w-full max-w-sm">
          <div className="mb-8 text-center">
            <BrandMark size={56} className="mx-auto mb-4" />
            <h1 className="text-2xl font-semibold tracking-tight">Bennett Agent</h1>
            <p className="mt-1.5 text-sm text-muted-foreground">输入验证码完成登录</p>
          </div>

          {notice ? (
            <p
              role="status"
              className="mb-4 rounded-md border border-emerald-500/30 bg-emerald-500/10 px-3 py-2.5 text-sm text-emerald-700 dark:text-emerald-300"
            >
              {notice}
            </p>
          ) : null}

          <form onSubmit={handleMfaSubmit} className="space-y-4">
            <div className="space-y-1.5">
              <label htmlFor="auth-mfa-code" className="text-sm font-medium">
                验证码
              </label>
              <Input
                id="auth-mfa-code"
                type="text"
                inputMode="numeric"
                name="mfa-code"
                autoComplete="one-time-code"
                autoCapitalize="none"
                autoCorrect="off"
                spellCheck={false}
                autoFocus
                required
                placeholder="六位验证码"
                value={mfaCode}
                onChange={(event) => setMfaCode(sanitizeTotpCode(event.target.value))}
                aria-describedby={error ? 'auth-error' : undefined}
              />
              <p className="text-xs text-muted-foreground">打开验证器 App，输入当前显示的六位验证码。</p>
            </div>

            {error ? (
              <div id="auth-error" role="alert">
                <p className="text-sm text-destructive">{error}</p>
              </div>
            ) : null}

            <Button type="submit" size="lg" className="w-full" disabled={!canSubmitMfa}>
              {pending ? <Loader2 className="animate-spin" /> : null}
              验证并登录
            </Button>
          </form>

          {onCancelMfa ? (
            <p className="mt-6 text-center text-sm text-muted-foreground">
              <button
                type="button"
                onClick={onCancelMfa}
                className="text-foreground underline-offset-4 hover:underline"
              >
                返回重新登录
              </button>
            </p>
          ) : null}
        </div>
      </div>
    );
  }

  // 高度交给 .app-shell（100dvh）：iOS Safari 的 100vh 是含地址栏的大视口，会把底部内容顶出可视区
  return (
    <div className="app-shell flex w-screen items-center justify-center bg-background px-4 font-sans text-foreground antialiased">
      <div className="absolute top-4 right-4">
        <ThemeSwitcher />
      </div>

      <div className="w-full max-w-sm">
        <div className="mb-8 text-center">
          <BrandMark size={56} className="mx-auto mb-4" />
          <h1 className="text-2xl font-semibold tracking-tight">Bennett Agent</h1>
          <p className="mt-1.5 text-sm text-muted-foreground">
            {isRegister ? '创建一个账号' : '登录以继续'}
          </p>
        </div>

        {notice ? (
          <p
            role="status"
            className="mb-4 rounded-md border border-emerald-500/30 bg-emerald-500/10 px-3 py-2.5 text-sm text-emerald-700 dark:text-emerald-300"
          >
            {notice}
          </p>
        ) : null}

        <form onSubmit={handleSubmit} className="space-y-4">
          <div className="space-y-1.5">
            <label htmlFor="auth-email" className="text-sm font-medium">
              邮箱
            </label>
            <Input
              id="auth-email"
              type="email"
              name="email"
              autoComplete="username"
              autoCapitalize="none"
              autoCorrect="off"
              spellCheck={false}
              autoFocus
              required
              value={email}
              onChange={(event) => setEmail(event.target.value)}
              aria-invalid={fields.emailInvalid || undefined}
              aria-describedby={fields.emailDescribedBy || undefined}
            />
          </div>

          <div className="space-y-1.5">
            <label htmlFor="auth-password" className="text-sm font-medium">
              密码
            </label>
            <div className="relative">
              <Input
                ref={passwordInputRef}
                id="auth-password"
                /* 显示/隐藏只改 input 的 type，值本身不动 —— 不做「把明文塞进另一个字段」
                   那种实现，避免密码在 DOM 里多一份副本 */
                type={showPassword ? 'text' : 'password'}
                name="password"
                autoComplete={isRegister ? 'new-password' : 'current-password'}
                required
                value={password}
                onChange={(event) => setPassword(event.target.value)}
                aria-invalid={fields.passwordInvalid || undefined}
                aria-describedby={fields.passwordDescribedBy || undefined}
                className="pr-10"
              />
              <button
                type="button"
                onClick={() => {
                  setShowPassword((visible) => !visible);
                  // 点击按钮会让输入框失焦；切完把焦点还回去，用户可以直接继续输入
                  passwordInputRef.current?.focus();
                }}
                aria-label={showPassword ? '隐藏密码' : '显示密码'}
                aria-pressed={showPassword}
                aria-controls="auth-password"
                title={showPassword ? '隐藏密码' : '显示密码'}
                className="absolute right-1.5 top-1/2 -translate-y-1/2 flex size-7 items-center justify-center rounded-md text-muted-foreground transition hover:bg-muted hover:text-foreground focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-ring/60 cursor-pointer"
              >
                {showPassword ? (
                  <EyeOff className="size-4" aria-hidden="true" />
                ) : (
                  <Eye className="size-4" aria-hidden="true" />
                )}
              </button>
            </div>
            {isRegister ? (
              <p
                id="auth-password-hint"
                className={tooShort ? 'text-xs text-destructive' : 'text-xs text-muted-foreground'}
              >
                至少 {MIN_PASSWORD_LENGTH} 个字符
              </p>
            ) : null}
          </div>

          {isRegister ? (
            <p className="text-xs text-muted-foreground">
              注册后是普通用户。需要管理后台权限请联系超级管理员开通。
            </p>
          ) : null}

          {/* role=alert：错误是异步出现的，屏幕阅读器需要被主动告知 */}
          {error ? (
            <div id="auth-error" role="alert" className="space-y-1.5">
              <p className="text-sm text-destructive">{error}</p>
              {/* 只是没探到会话时，重输密码是多余的：会话 cookie 可能完全有效 */}
              {probeFailed && onRetryProbe ? (
                // 用带边框的按钮而不是一行下划线小字：在这种状态下它是**主行动**
                // （用户不该为了一个网络抖动重新输密码），埋在提示文字里会被忽略。
                <Button
                  type="button"
                  variant="outline"
                  size="sm"
                  onClick={onRetryProbe}
                  disabled={pending}
                  className="cursor-pointer gap-1.5"
                >
                  <RefreshCw className="size-3.5" aria-hidden="true" />
                  重试检查登录状态
                </Button>
              ) : null}
            </div>
          ) : null}

          <Button type="submit" size="lg" className="w-full" disabled={!canSubmit}>
            {pending ? <Loader2 className="animate-spin" /> : null}
            {isRegister ? '注册并登录' : '登录'}
          </Button>
        </form>

        <p className="mt-6 text-center text-sm text-muted-foreground">
          {isRegister ? '已有账号？' : '还没有账号？'}
          <button
            type="button"
            onClick={switchMode}
            className="ml-1 text-foreground underline-offset-4 hover:underline"
          >
            {isRegister ? '去登录' : '去注册'}
          </button>
        </p>
      </div>
    </div>
  );
}
