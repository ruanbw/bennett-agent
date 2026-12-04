/**
 * 登录后回跳目标的白名单校验。
 *
 * 这是安全边界而不是 UI 细节：`state.from` 只有在「被守卫拦下」时才由本站写入，但把
 * 用户送进登录页的入口（外部链接、书签、其他页面）都能顺手塞一个 history state。
 * 旧实现只判 `startsWith('/')`，于是 `//evil.com`（协议相对 URL）会被 `navigate()`
 * 当成站外地址——刚输完密码的管理员被送到钓鱼页，而地址栏跳转前还是本站域名。
 *
 * 组件渲染由 Playwright 覆盖；这里锁纯函数，node 环境即可跑（仓库不装 jsdom）。
 */

import { describe, expect, it } from 'vitest';

import { safeRedirectPath } from './LoginPage';

describe('safeRedirectPath', () => {
  it('同源绝对路径原样保留（含查询串，深链回跳要用它）', () => {
    expect(safeRedirectPath('/providers')).toBe('/providers');
    expect(safeRedirectPath('/users?page=2&q=ab')).toBe('/users?page=2&q=ab');
    expect(safeRedirectPath('/')).toBe('/');
  });

  it('协议相对 URL 回落到 /：`//evil.com` 会被浏览器当成 https://evil.com', () => {
    expect(safeRedirectPath('//evil.com')).toBe('/');
    expect(safeRedirectPath('//evil.com/providers')).toBe('/');
    // 三个斜杠同样跳站外（解析出的 host 仍是 evil.com）
    expect(safeRedirectPath('///evil.com')).toBe('/');
  });

  it('反斜杠变体回落到 /：浏览器把 `\\` 当路径分隔符，`/\\evil.com` 等价于 `//evil.com`', () => {
    expect(safeRedirectPath('/\\evil.com')).toBe('/');
    expect(safeRedirectPath('/\\/evil.com')).toBe('/');
  });

  it('控制字符变体回落到 /：URL 解析器会剔掉 TAB/LF/CR，`/\\t/evil.com` 变成 `//evil.com`', () => {
    expect(safeRedirectPath('/\t/evil.com')).toBe('/');
    expect(safeRedirectPath('/\n/evil.com')).toBe('/');
    expect(safeRedirectPath('/\r/evil.com')).toBe('/');
  });

  it('站外绝对 URL、相对路径、空值与错误类型都回落到 /', () => {
    expect(safeRedirectPath('https://evil.com')).toBe('/');
    expect(safeRedirectPath('http://evil.com/providers')).toBe('/');
    expect(safeRedirectPath('evil.com')).toBe('/');
    expect(safeRedirectPath('providers')).toBe('/');
    expect(safeRedirectPath('')).toBe('/');
    expect(safeRedirectPath(null)).toBe('/');
    expect(safeRedirectPath(undefined)).toBe('/');
    expect(safeRedirectPath(42)).toBe('/');
    expect(safeRedirectPath({ path: '/providers' })).toBe('/');
    expect(safeRedirectPath(['/providers'])).toBe('/');
  });
});
