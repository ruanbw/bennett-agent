import { describe, expect, it } from 'vitest';

import { ChatRequestError } from '../lib/chat-request-error';
import { describeConnectionFailure } from '../lib/connection-failure';
import type { AuthUser } from '../lib/auth';
import { applyTotpEnabled, SESSION_EXPIRED_MESSAGE } from './use-auth';

/**
 * 会话失效时的那句提示。
 *
 * `useAuth` 本身是 hook，而本仓库没有 jsdom、也没有能跑 effect 的 renderer，所以这里
 * 钉的是它的**文案契约**：全局 401 处理会把这句话放进 `error`，登录页的 `role="alert"`
 * 原样念出来。同一句文案必须与消息区 401 的说法一致——同一次失效在界面上有两种说法，
 * 用户会以为是两个不同的问题。
 */
describe('会话失效的提示', () => {
  it('与消息区 401 的说明逐字一致', () => {
    expect(describeConnectionFailure(new ChatRequestError(401)).message).toBe(SESSION_EXPIRED_MESSAGE);
  });

  it('说清是「失效」并给出下一步（重新登录），不是一句泛泛的失败', () => {
    expect(SESSION_EXPIRED_MESSAGE).toContain('失效');
    expect(SESSION_EXPIRED_MESSAGE).toContain('重新登录');
  });
});

/**
 * 设置页只在打开时挂载：MFA 启用/关闭成功后，如果只翻转组件内部的局部 state，
 * 关掉设置页再打开会重新用 `/me` 的旧 `totp_enabled` 初始化（启用后仍显示未启用，
 * 再点启用还会 409）。成功的那一刻必须同步回 useAuth 的 user。
 */
describe('MFA 状态回填到 useAuth 的 user', () => {
  const user: AuthUser = {
    id: 'u1',
    email: 'user@example.com',
    is_active: true,
    is_superuser: false,
    is_verified: true,
    role: 'user',
    totp_enabled: false,
  };

  it('启用成功后 totp_enabled 变为 true（设置页关闭重开读到的就是新值）', () => {
    const next = applyTotpEnabled(user, true);

    expect(next?.totp_enabled).toBe(true);
    // 不改原对象：React 的 state 更新依赖新引用
    expect(user.totp_enabled).toBe(false);
    expect(next).not.toBe(user);
  });

  it('关闭成功后 totp_enabled 回到 false', () => {
    const enabled = applyTotpEnabled(user, true);

    expect(applyTotpEnabled(enabled, false)?.totp_enabled).toBe(false);
  });

  it('未登录时没有 user 可回填，保持 null', () => {
    expect(applyTotpEnabled(null, true)).toBeNull();
  });
});
