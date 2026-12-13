/**
 * 重置页纯逻辑锁：路径判定、令牌从查询串的取法（缺失/空白回 null）、确认密码一致性、
 * 成功回跳的提示参数。组件渲染在 ResetPasswordPage.test.ts 里另锁。
 */

import { describe, expect, it } from 'vitest';

import { MIN_PASSWORD_LENGTH } from './constants';
import {
  isPasswordResetPath,
  passwordResetSuccessMessage,
  passwordResetSuccessPath,
  readResetPasswordToken,
  validatePasswordResetDraft,
} from './password-reset';

describe('isPasswordResetPath', () => {
  it('认 /reset-password 与带尾斜杠的写法', () => {
    expect(isPasswordResetPath('/reset-password')).toBe(true);
    expect(isPasswordResetPath('/reset-password/')).toBe(true);
  });

  it('其他路径不是重置页', () => {
    expect(isPasswordResetPath('/')).toBe(false);
    expect(isPasswordResetPath('/login')).toBe(false);
    expect(isPasswordResetPath('/reset-password/extra')).toBe(false);
  });
});

describe('readResetPasswordToken', () => {
  it('从查询串取出 token（管理员转交链接的形状）', () => {
    expect(readResetPasswordToken('?token=abc.def.ghi')).toBe('abc.def.ghi');
    expect(readResetPasswordToken('token=abc')).toBe('abc');
  });

  it('参数缺失或空白时回 null（页面据此显示「链接不完整」而不是空白表单）', () => {
    expect(readResetPasswordToken('')).toBeNull();
    expect(readResetPasswordToken('?other=1')).toBeNull();
    expect(readResetPasswordToken('?token=')).toBeNull();
    expect(readResetPasswordToken('?token=%20%20')).toBeNull();
  });

  it('重复参数只取第一个', () => {
    expect(readResetPasswordToken('?token=first&token=second')).toBe('first');
  });
});

describe('validatePasswordResetDraft', () => {
  it('合法输入返回 null', () => {
    expect(
      validatePasswordResetDraft({ password: 'new-password-123', confirm: 'new-password-123' }),
    ).toBeNull();
  });

  it('新密码太短时指向密码框（与后端同一长度口径，强度以服务端为准）', () => {
    const short = 'a'.repeat(MIN_PASSWORD_LENGTH - 1);
    expect(validatePasswordResetDraft({ password: short, confirm: short })).toEqual({
      field: 'password',
      message: `新密码至少需要 ${MIN_PASSWORD_LENGTH} 个字符`,
    });
  });

  it('两次不一致时指向确认框', () => {
    expect(
      validatePasswordResetDraft({ password: 'new-password-123', confirm: 'new-password-124' }),
    ).toEqual({ field: 'confirm', message: '两次输入的新密码不一致' });
  });

  it('长度不足优先于不一致（与改密表单同一顺序）', () => {
    expect(validatePasswordResetDraft({ password: 'short', confirm: 'other' })).toMatchObject({
      field: 'password',
    });
  });
});

describe('重置成功回跳', () => {
  it('成功路径只带提示参数、不带令牌', () => {
    const path = passwordResetSuccessPath();
    expect(path).toBe('/?password_reset=success');
    expect(path).not.toContain('token');
  });

  it('登录页从提示参数读出可读文案；没有该参数时不显示', () => {
    expect(passwordResetSuccessMessage('?password_reset=success')).toBe('密码已重置，请用新密码登录');
    expect(passwordResetSuccessMessage('?token=abc')).toBeNull();
    expect(passwordResetSuccessMessage('')).toBeNull();
  });
});
