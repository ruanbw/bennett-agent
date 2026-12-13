/**
 * 重置页的静态结构锁（node 环境 renderToStaticMarkup，不驱动交互）。
 *
 * 两条最容易改坏的语义：
 * - 没有 token 时不渲染表单，只给「链接不完整」的明确状态和回登录页的路；
 * - 有 token 时两个密码框都是密文、新密码框自动完成属性正确（浏览器据此提供强密码建议），
 *   提交按钮在初始态可达（空表单先由本地校验拦，服务端才是权威）。
 */

import { createElement } from 'react';
import { renderToStaticMarkup } from 'react-dom/server';
import { describe, expect, it } from 'vitest';

import { ResetPasswordPage } from './ResetPasswordPage';

const render = (token: string | null) =>
  renderToStaticMarkup(createElement(ResetPasswordPage, { token }));

describe('ResetPasswordPage', () => {
  it('没有 token 时显示「链接不完整」并给回登录页的入口，不渲染密码表单', () => {
    const html = render(null);

    expect(html).toContain('链接不完整，请向管理员索取完整链接后重试');
    expect(html).toContain('返回登录');
    expect(html).not.toContain('id="reset-password"');
    expect(html).not.toContain('<form');
  });

  it('有 token 时渲染新密码与确认新密码两框（均密文）', () => {
    const html = render('abc.def.ghi');

    expect(html).toContain('id="reset-password"');
    expect(html).toContain('id="reset-password-confirm"');
    expect(html).toMatch(/type="password"[^>]*id="reset-password"/);
    expect(html).toMatch(/type="password"[^>]*id="reset-password-confirm"/);
    expect(html).toContain('autoComplete="new-password"');
    expect(html).toContain('设置新密码');
    // 令牌值本身绝不回显到页面上（只活在请求里）
    expect(html).not.toContain('abc.def.ghi');
  });
});
