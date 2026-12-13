import { describe, expect, it } from 'vitest';

import { isTotpCodeComplete, readTotpEnabled, sanitizeTotpCode } from './mfa';

/**
 * 两步验证纯逻辑：验证码净化只留数字并截到六位——登录第二步与设置页启用/关闭共用。
 * 服务端 pyotp 才是权威校验，这里锁的是「输入框里看到的永远是六位以内数字」这个前端契约。
 */
describe('sanitizeTotpCode', () => {
  it('去掉空格与连字符（从验证器 App 复制的常见形状）', () => {
    expect(sanitizeTotpCode('123 456')).toBe('123456');
    expect(sanitizeTotpCode('123-456')).toBe('123456');
    expect(sanitizeTotpCode(' 123456 ')).toBe('123456');
  });

  it('去掉全部非数字字符', () => {
    expect(sanitizeTotpCode('abc123def456')).toBe('123456');
    expect(sanitizeTotpCode('')).toBe('');
    expect(sanitizeTotpCode('没有数字')).toBe('');
  });

  it('超过六位截断，多余尾巴丢弃而不是滚动窗口', () => {
    expect(sanitizeTotpCode('1234567890')).toBe('123456');
  });
});

describe('isTotpCodeComplete', () => {
  it('恰好六位数字才完成', () => {
    expect(isTotpCodeComplete('123456')).toBe(true);
    expect(isTotpCodeComplete('123 456')).toBe(true);
  });

  it('不足六位（或净化后不足）不完成', () => {
    expect(isTotpCodeComplete('12345')).toBe(false);
    expect(isTotpCodeComplete('')).toBe(false);
    expect(isTotpCodeComplete('12 34')).toBe(false);
  });
});

describe('readTotpEnabled', () => {
  it('只有显式 true 算启用，缺失/旧响应/null 都按未启用（默认关）', () => {
    expect(readTotpEnabled({ totp_enabled: true })).toBe(true);
    expect(readTotpEnabled({ totp_enabled: false })).toBe(false);
    expect(readTotpEnabled({})).toBe(false);
    expect(readTotpEnabled(null)).toBe(false);
    expect(readTotpEnabled(undefined)).toBe(false);
  });
});
