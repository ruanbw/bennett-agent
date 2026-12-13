/**
 * 设置新密码页（管理员签发令牌的消费端）。
 *
 * 入口没有邮件：管理员在后台签发后，把 `<站点>/reset-password?token=...` 通过安全渠道
 * 交给用户。本页只把 URL 里的令牌放进组件状态、随提交发一次后端——不进任何持久化
 * （状态之外不落 localStorage / 草稿），组件卸载即弃。成功后立刻跳回登录页并提示
 * 「密码已重置，请用新密码登录」；服务端会让该账号全部旧会话失效，本页不自动登录。
 *
 * 没有 token 参数时不渲染表单：只说清「链接不完整，请向管理员索取完整链接」，免得用户
 * 对着一张注定提交失败的表单猜。令牌是否有效、是否已过期一律以服务端为准，
 * 前端只做长度/一致性的即时反馈。
 */

import { useCallback, useState, type FormEvent } from 'react';
import { Loader2 } from 'lucide-react';

import { resetPassword } from '../lib/auth';
import { MIN_PASSWORD_LENGTH } from '../lib/constants';
import {
  passwordResetSuccessPath,
  validatePasswordResetDraft,
} from '../lib/password-reset';
import { BrandMark } from './BrandMark';
import { ThemeSwitcher } from './ThemeSwitcher';
import { Button } from './ui/button';
import { Input } from './ui/input';

export interface ResetPasswordPageProps {
  /** URL 查询串里的令牌；无参数（或为空白）时传 null，页面走「链接不完整」状态。 */
  token: string | null;
  /** 成功后的去向；缺省跳回登录页并带上「已重置」提示。 */
  onResetDone?: () => void;
}

export function ResetPasswordPage({ token, onResetDone }: ResetPasswordPageProps) {
  const [password, setPassword] = useState('');
  const [confirm, setConfirm] = useState('');
  const [pending, setPending] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [done, setDone] = useState(false);

  const goToLogin = useCallback(() => {
    if (onResetDone) {
      onResetDone();
      return;
    }
    window.location.assign(passwordResetSuccessPath());
  }, [onResetDone]);

  const handleSubmit = useCallback(
    async (event: FormEvent<HTMLFormElement>) => {
      event.preventDefault();
      if (!token || pending || done) return;

      const issue = validatePasswordResetDraft({ password, confirm });
      if (issue) {
        setError(issue.message);
        return;
      }

      setPending(true);
      setError(null);
      const result = await resetPassword({ token, password });
      setPending(false);

      if (!result.ok) {
        // 失败留在原页：服务端的 detail 已经在 resetPassword 里翻成可读文案
        // （统一 token 错误一句、强度错误透出原因），用户改完可原地重试。
        setError(result.message);
        return;
      }

      // 成功：密码与令牌当场清掉（令牌只活在这次提交里），跳回登录页用新密码登录。
      setPassword('');
      setConfirm('');
      setDone(true);
      goToLogin();
    },
    [confirm, done, goToLogin, password, pending, token],
  );

  const canSubmit = password.length > 0 && confirm.length > 0 && !pending && !done;

  return (
    <div className="app-shell flex w-screen items-center justify-center bg-background px-4 font-sans text-foreground antialiased">
      <div className="absolute top-4 right-4">
        <ThemeSwitcher />
      </div>

      <div className="w-full max-w-sm">
        <div className="mb-8 text-center">
          <BrandMark size={56} className="mx-auto mb-4" />
          <h1 className="text-2xl font-semibold tracking-tight">设置新密码</h1>
          <p className="mt-1.5 text-sm text-muted-foreground">
            用管理员发给你的重置链接设置新密码
          </p>
        </div>

        {!token ? (
          <div className="space-y-4">
            <div role="alert" className="rounded-md border border-destructive/30 bg-destructive/10 px-3 py-2.5">
              <p className="text-sm text-destructive">链接不完整，请向管理员索取完整链接后重试。</p>
              <p className="mt-1 text-xs text-muted-foreground">
                重置链接需要带有管理员签发的令牌（形如
                <span className="font-mono"> /reset-password?token=…</span>
                ）。直接打开本页地址是得不到重置表单的。
              </p>
            </div>
            <Button
              type="button"
              size="lg"
              variant="outline"
              className="w-full"
              onClick={() => window.location.assign('/')}
            >
              返回登录
            </Button>
          </div>
        ) : done ? (
          <div className="space-y-4">
            <p role="status" className="text-sm text-emerald-700 dark:text-emerald-300">
              密码已重置成功，正在跳转到登录页…
            </p>
          </div>
        ) : (
          <form onSubmit={handleSubmit} className="space-y-4">
            <div className="space-y-1.5">
              <label htmlFor="reset-password" className="text-sm font-medium">
                新密码
              </label>
              <Input
                id="reset-password"
                type="password"
                name="password"
                autoComplete="new-password"
                autoFocus
                required
                value={password}
                disabled={pending}
                onChange={(event) => {
                  setPassword(event.target.value);
                  if (error) setError(null);
                }}
                aria-describedby={error ? 'reset-error reset-password-hint' : 'reset-password-hint'}
              />
              <p id="reset-password-hint" className="text-xs text-muted-foreground">
                至少 {MIN_PASSWORD_LENGTH} 个字符
              </p>
            </div>

            <div className="space-y-1.5">
              <label htmlFor="reset-password-confirm" className="text-sm font-medium">
                确认新密码
              </label>
              <Input
                id="reset-password-confirm"
                type="password"
                name="passwordConfirm"
                autoComplete="new-password"
                required
                value={confirm}
                disabled={pending}
                onChange={(event) => {
                  setConfirm(event.target.value);
                  if (error) setError(null);
                }}
                aria-describedby={error ? 'reset-error' : undefined}
              />
            </div>

            {/* role=alert：服务端错误是异步出现的结论，屏幕阅读器需要被主动告知 */}
            {error ? (
              <p id="reset-error" role="alert" className="text-sm text-destructive">
                {error}
              </p>
            ) : null}

            <Button type="submit" size="lg" className="w-full" disabled={!canSubmit}>
              {pending ? <Loader2 className="animate-spin" aria-hidden="true" /> : null}
              {pending ? '提交中…' : '设置新密码'}
            </Button>

            <p className="text-center text-xs text-muted-foreground">
              设置成功后，旧的登录会话会全部失效，请用新密码重新登录。
            </p>
          </form>
        )}
      </div>
    </div>
  );
}
