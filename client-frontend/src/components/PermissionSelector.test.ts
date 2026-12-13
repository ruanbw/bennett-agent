/**
 * 权限选择器触发器的静态结构锁。
 *
 * 菜单展开后的交互依赖浏览器事件，纯函数那半由 `lib/permissions.test.ts` 覆盖；
 * 这里只锁「闭着的时候用户看到什么、读屏听到什么」，以及危险权限不能被静默藏起来。
 *
 * step-up 拦截（密码框弹窗/成功打开开关）没有 jsdom 测不了交互，这里只锁静态那半：
 * 对话框关着的时候不渲染密码框、对话框文案常量存在且说清有效期。
 */

import { createElement } from 'react';
import { renderToStaticMarkup } from 'react-dom/server';
import { describe, expect, it, vi } from 'vitest';

// 选择器只 import 了 verifyStepUp；静态渲染不需要真实的 db/api 链路（同 PasswordChangeForm.test.ts 的先例）
vi.mock('@/lib/auth', () => ({ verifyStepUp: vi.fn() }));

import {
  FALLBACK_PERMISSION_CATALOG,
  FALLBACK_PERMISSION_PRESETS,
  STEP_UP_DIALOG_DESCRIPTION,
  STEP_UP_DIALOG_TITLE,
  defaultSelection,
} from '@/lib/permissions';
import { PermissionSelector } from './PermissionSelector';

function render() {
  return renderToStaticMarkup(
    createElement(PermissionSelector, {
      catalog: FALLBACK_PERMISSION_CATALOG,
      presets: FALLBACK_PERMISSION_PRESETS,
      defaultPermissions: defaultSelection().permissions,
      disabled: false,
    }),
  );
}

describe('PermissionSelector 触发器', () => {
  it('显示「权限 · 当前预设」，默认是每次询问', () => {
    const html = render();
    expect(html).toContain('权限 · 每次询问');
    expect(html).toContain('aria-haspopup="menu"');
    expect(html).toContain('aria-expanded="false"');
  });

  it('无障碍名把「权限」和当前档位合成一句话', () => {
    expect(render()).toContain('aria-label="权限：每次询问"');
  });

  it('是行内块，交给输入框工具条的 flex 压缩', () => {
    expect(render()).toContain('relative inline-block min-w-0');
  });

  it('step-up 对话框关着时不渲染密码框，不占触发器画面', () => {
    const html = render();
    expect(html).not.toContain('type="password"');
    expect(html).not.toContain(STEP_UP_DIALOG_TITLE);
  });

  it('step-up 对话框文案常量存在：标题点明验证密码，说明点明对象与约 5 分钟有效期', () => {
    expect(STEP_UP_DIALOG_TITLE).toContain('验证密码');
    expect(STEP_UP_DIALOG_DESCRIPTION).toContain('执行命令');
    expect(STEP_UP_DIALOG_DESCRIPTION).toContain('环境管理');
    expect(STEP_UP_DIALOG_DESCRIPTION).toContain('高风险操作');
    expect(STEP_UP_DIALOG_DESCRIPTION).toContain('5 分钟');
  });
});
