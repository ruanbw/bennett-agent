/**
 * 两步验证（TOTP）的纯逻辑：验证码输入净化与完成判定。
 *
 * 与用户端 `client-frontend/src/lib/mfa.ts` 同一套规则，抽成纯函数是为了能在 node 环境的
 * vitest 里直接测（管理后台没有 jsdom）：用户从验证器 App 复制的验证码常带空格，
 * 只留数字、最多六位；服务端还会再归一化一次（`app/services/mfa.py:clean_totp_code`），
 * 前端净化只是即时反馈，不是安全边界。
 */

/** 验证码长度（RFC 6238 默认六位，与服务端 pyotp 的默认 digits 一致）。 */
export const TOTP_CODE_LENGTH = 6

/** 把任意输入净化成验证码：只保留数字，截断到六位（多输入的尾巴直接丢弃，不报错）。 */
export function sanitizeTotpCode(value: string): string {
  return value.replace(/\D/g, '').slice(0, TOTP_CODE_LENGTH)
}

/** 净化后的验证码是否已满六位（提交按钮的可用条件；服务端仍以 pyotp 校验为准）。 */
export function isTotpCodeComplete(value: string): boolean {
  return sanitizeTotpCode(value).length === TOTP_CODE_LENGTH
}
