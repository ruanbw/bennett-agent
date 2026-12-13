/**
 * 审批卡片的静态结构锁。
 *
 * 交互（逐条表态、二次确认、提交时锁住）由 Playwright 覆盖；这里锁那些改样式或
 * 改分支时最容易丢、却直接决定「用户能不能做出知情决定」的东西：
 *
 * 1. **参数必须显示**：工具名不足以判断后果（`delete_document` 删的是哪一篇？）；
 * 2. **风险等级必须显示**：用户要能看出哪条是不可撤销的；
 * 3. **未表态时提交按钮不可用**：否则用户会以为「没选的等于没批准」，而实现若改成
 *    默认拒绝，模型就会收到一个用户没做出的决定。
 */

import { createElement } from 'react';
import { renderToStaticMarkup } from 'react-dom/server';
import { describe, expect, it, vi } from 'vitest';

import { ApprovalCard } from './approval-card';

const dangerousCall = {
  toolCallId: 'c1',
  toolName: 'delete_document',
  argsText: '{"document_id": 42, "confirm": true}',
  description: '删除一篇知识库文档（不可撤销）',
  riskLevel: 'dangerous',
};

const readOnlyCall = {
  toolCallId: 'c2',
  toolName: 'search_knowledge_base',
  argsText: '{"query": "退款"}',
  description: '在知识库里检索',
  riskLevel: 'read_only',
  permissions: [] as string[],
  permissionLabels: [] as string[],
};

const execCall = {
  toolCallId: 'c3',
  toolName: 'sandbox_exec',
  argsText: '{"command": "ls -la"}',
  description: '在隔离环境里执行 shell 命令',
  riskLevel: 'safe_write',
  permissions: ['execute'],
  permissionLabels: ['执行命令'],
};

const writeFileCall = {
  toolCallId: 'c9',
  toolName: 'sandbox_write_file',
  argsText: JSON.stringify({
    path: '/home/sandbox/workspace/notes.md',
    content: '第一行\n第二行是正文里一段很长的内容',
  }),
  description: '把文本写入文件',
  riskLevel: 'safe_write',
  permissions: ['write'],
  permissionLabels: ['写入文件'],
};

function render(toolCalls = [dangerousCall]) {
  return renderToStaticMarkup(
    createElement(ApprovalCard, { toolCalls, onSubmit: vi.fn(async () => true) }),
  );
}

describe('ApprovalCard', () => {
  it('显示工具名、说明与完整参数', () => {
    const html = render();

    expect(html).toContain('delete_document');
    expect(html).toContain('删除一篇知识库文档');
    // 参数是审批的核心信息：没有它，用户只能盲签
    expect(html).toContain('document_id');
    expect(html).toContain('42');
  });

  it('显示风险等级', () => {
    expect(render()).toContain('高风险');
    expect(render([readOnlyCall])).toContain('只读');
  });

  it('说清「尚未执行」', () => {
    expect(render()).toContain('尚未执行');
  });

  it('显示调用需要的权限，并给出「本次会话允许」入口', () => {
    const html = render([execCall]);

    expect(html).toContain('需要权限：');
    expect(html).toContain('执行命令');
    expect(html).toContain('本次会话允许');
    // 没有声明权限的调用（例如未知风险触发的审批）不该出现一个无意义的「允许」按钮
    expect(render([readOnlyCall])).not.toContain('本次会话允许');
  });

  /**
   * S5：卡片静默出现 = 用户不知道有东西在等他表态。
   *
   * 这几条只锁静态结构——真实焦点在浏览器侧，纯函数那半在 `approval-focus.test.ts`。
   */
  it('挂一块即时播报（role=alert + sr-only），提醒读屏用户有调用待批', () => {
    const html = render([dangerousCall, readOnlyCall]);

    // role=alert 是隐式 assertive 实时区域：节点插入即播报
    expect(html).toContain('role="alert"');
    expect(html).toContain('sr-only');
    // 播报内容要说清条数，不能只说「需要审批」
    expect(html).toContain('2 条工具调用需要你批准');
  });

  it('播报文案挂在卡片的 aria-describedby 上，聚焦卡片时能听到', () => {
    const html = render();

    const describedBy = html.match(/aria-describedby="([^"]+)"/)?.[1];
    expect(describedBy, '卡片没有 aria-describedby').toBeTruthy();
    // 被引用的那个 id 必须真实存在于同一份 HTML 里，否则读屏读到的是空
    expect(html).toContain(`id="${describedBy}"`);
  });

  it('容器可被脚本聚焦但不在 Tab 序列里（焦点接管用它，Tab 不额外停一站）', () => {
    const html = render();
    const container = html.slice(0, html.indexOf('>') + 1);

    expect(container).toContain('tabindex="-1"');
    // 有 tabindex="-1" 就足够被 focus()；不要把它写成 0（那会让 Tab 多停一站）
    expect(container).not.toContain('tabindex="0"');
  });

  it('「批准」按钮保持普通按钮语义，不会因为焦点接管而变成默认动作', () => {
    const html = render();

    // 阻止「聚焦即批准」：不放 autofocus，也不给它 primary 那种默认动作的样式语义
    expect(html).not.toContain('autofocus');
  });

  it('未表态时「提交决定」按钮是禁用的', () => {
    const html = render();

    // 把断言绑在**那个**按钮上：先取出「提交决定」所在按钮的完整标签块，再要求它
    // 带 disabled。只断言页面里存在 disabled 是没有意义的——忽略按钮、禁用图标都可能
    // 让用例通过，而提交其实仍可点。
    const submitButton = html.match(/<button[^>]*>(?:(?!<\/button>).)*?提交决定(?:(?!<\/button>).)*?<\/button>/s)?.[0];
    expect(submitButton, '没找到提交按钮').toBeTruthy();
    expect(submitButton).toContain('disabled=""');
  });

  it('多条调用时显示待确认数量', () => {
    expect(render([dangerousCall, readOnlyCall])).toContain('2 条待确认');
  });

  it('参数为空对象时给出可读占位而不是一对空花括号', () => {
    const html = render([{ ...readOnlyCall, argsText: '{}' }]);

    expect(html).toContain('无参数');
  });

  it('参数不是合法 JSON 时原样显示，不吞掉', () => {
    const html = render([{ ...readOnlyCall, argsText: '{broken' }]);

    expect(html).toContain('broken');
  });

  it('sandbox_exec 的命令单独成块显示，不再埋在一整段 JSON 里', () => {
    const html = render([execCall]);

    expect(html).toContain('ls -la');
    // 命令是审批的核心信息：还要让用户自己在 JSON 里找 `"command"` 就等于没给
    expect(html).not.toContain('&quot;command&quot;');
    expect(html).not.toContain('"command"');
  });

  it('sandbox_write_file 只显示路径与内容摘要，不把后文铺上卡片', () => {
    const html = render([writeFileCall]);
    const content = '第一行\n第二行是正文里一段很长的内容';

    expect(html).toContain('/home/sandbox/workspace/notes.md');
    expect(html).toContain('第一行');
    expect(html).toContain(`${content.length} 字符`);
    expect(html).not.toContain('第二行是正文里一段很长的内容');
  });

  it('未选择「拒绝」时不渲染理由输入框（展开只随逐条拒绝）', () => {
    expect(render()).not.toContain('告诉模型为什么拒绝');
    expect(render([execCall])).not.toContain('告诉模型为什么拒绝');
  });

  it('提供忽略入口', () => {
    const html = renderToStaticMarkup(
      createElement(ApprovalCard, {
        toolCalls: [dangerousCall],
        onSubmit: vi.fn(async () => true),
        onDismiss: vi.fn(),
      }),
    );

    expect(html).toContain('暂不处理这些调用');
  });
});

describe('ApprovalCard 只读副本', () => {
  const renderWith = (readOnly: boolean) =>
    renderToStaticMarkup(
      createElement(ApprovalCard, {
        toolCalls: [dangerousCall],
        onSubmit: vi.fn(async () => true),
        onDismiss: vi.fn(),
        readOnly,
      }),
    );

  it('跨设备副本不渲染提交、批准、拒绝按钮', () => {
    const html = renderWith(true);

    expect(html).toContain('原设备');
    expect(html).not.toContain('提交决定');
    expect(html).not.toContain('批准一次');
    expect(html).not.toContain('全部批准');
    // 忽略也会改动共享状态，只读副本不提供
    expect(html).not.toContain('暂不处理这些调用');
  });

  it('正常卡片仍然提供提交按钮', () => {
    expect(renderWith(false)).toContain('提交决定');
  });
});
