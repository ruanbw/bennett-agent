/**
 * 重置密码页的纯逻辑：路径判定、URL 里令牌的取法、表单校验、重置成功后的提示。
 *
 * 没有邮件通道：管理员签发令牌后线下把 `<站点>/reset-password?token=...` 交给用户，
 * 令牌只存在于本页面的内存状态里——不进 localStorage / 草稿 / 任何持久化，页面卸载即弃。
 * 强度校验只是**即时反馈**：服务端（`UserManager.validate_password`）有同一套规则且只有它算数。
 */

import { MIN_PASSWORD_LENGTH } from './constants';

/** 重置页路径，与后端消费端点同名。应用没有引入路由库，路径判定就这一条规则。 */
export const RESET_PASSWORD_PATH = '/reset-password';

/** 重置成功跳登录页时带的提示参数（值不是凭据，只是让登录页知道该显示哪句话）。 */
export const PASSWORD_RESET_SUCCESS_PARAM = 'password_reset';
export const PASSWORD_RESET_SUCCESS_VALUE = 'success';
export const PASSWORD_RESET_SUCCESS_MESSAGE = '密码已重置，请用新密码登录';

export function isPasswordResetPath(pathname: string): boolean {
  return pathname === RESET_PASSWORD_PATH || pathname === `${RESET_PASSWORD_PATH}/`;
}

/**
 * 从查询串取重置令牌。取不到（参数缺失 / 空白）返回 null：页面据此显示「链接不完整」，
 * 而不是渲染一张没法提交的表单让用户猜。只取第一个值——重复参数时后者多半是拼接失误。
 */
export function readResetPasswordToken(search: string): string | null {
  const token = new URLSearchParams(search).get('token')?.trim();
  return token ? token : null;
}

/** 重置成功回跳的链接：去查询串里的令牌（已消费，不该留在地址栏），只留提示参数。 */
export function passwordResetSuccessPath(): string {
  return `/?${PASSWORD_RESET_SUCCESS_PARAM}=${PASSWORD_RESET_SUCCESS_VALUE}`;
}

/** 查询串里带重置成功提示时返回给登录页的话；没有则 null（登录页不显示任何新内容）。 */
export function passwordResetSuccessMessage(search: string): string | null {
  return new URLSearchParams(search).get(PASSWORD_RESET_SUCCESS_PARAM) ===
    PASSWORD_RESET_SUCCESS_VALUE
    ? PASSWORD_RESET_SUCCESS_MESSAGE
    : null;
}

export interface PasswordResetDraft {
  password: string;
  confirm: string;
}

export type PasswordResetField = 'password' | 'confirm';

export interface PasswordResetIssue {
  field: PasswordResetField;
  message: string;
}

/**
 * 返回第一条不满足的规则；全部通过返回 null。
 *
 * 顺序与改密表单一致：先报「太短」再报「不一致」——长度是用户自己能立刻改的，
 * 而两次不一致往往是因为第一遍就输错了。规则一律以前端常量为准做即时反馈，
 * 服务端是同一套校验的权威（绕过前端直接调接口同样会被拒）。
 */
export function validatePasswordResetDraft(
  draft: PasswordResetDraft,
): PasswordResetIssue | null {
  if (draft.password.length < MIN_PASSWORD_LENGTH) {
    return {
      field: 'password',
      message: `新密码至少需要 ${MIN_PASSWORD_LENGTH} 个字符`,
    };
  }
  if (draft.confirm !== draft.password) {
    return { field: 'confirm', message: '两次输入的新密码不一致' };
  }
  return null;
}
