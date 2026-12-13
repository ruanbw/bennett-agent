/**
 * 审批卡参数展示分渲染的纯函数锁（抽法与 `approval-focus.ts` 同一理由：
 * 没有 DOM 渲染器，能验的只有「给定工具名 + 入参文本 → 展示视图」）。
 *
 * 1. `sandbox_exec` 的 `command` 单独成块，多行命令保留换行，超长截断并报省略数；
 * 2. `sandbox_write_file` 只给路径 + 首行 + 总字符数，绝不把整份文件铺上卡片；
 * 3. 形状对不上的回落美化 JSON——摘要化不能把入参藏起来。
 */

import { describe, expect, it } from 'vitest';

import {
  APPROVAL_COMMAND_MAX_CHARS,
  APPROVAL_FIRST_LINE_MAX_CHARS,
  describeApprovalArgs,
} from './approval-args';

describe('describeApprovalArgs · sandbox_exec', () => {
  it('把 command 单独成块，多行命令保留换行', () => {
    const view = describeApprovalArgs(
      'sandbox_exec',
      JSON.stringify({ command: 'cd /home/sandbox/workspace\nls -la\nnpm test' }),
    );

    expect(view.kind).toBe('command');
    if (view.kind !== 'command') return;
    expect(view.command).toBe('cd /home/sandbox/workspace\nls -la\nnpm test');
    expect(view.truncated).toBe(false);
    expect(view.omittedChars).toBe(0);
    expect(view.extraText).toBeNull();
  });

  it('command 之外的字段（如 timeout_s）仍以 JSON 附带显示，不丢信息', () => {
    const view = describeApprovalArgs(
      'sandbox_exec',
      JSON.stringify({ command: 'ls', timeout_s: 30 }),
    );

    expect(view.kind).toBe('command');
    if (view.kind !== 'command') return;
    expect(view.extraText).toContain('timeout_s');
    expect(view.extraText).toContain('30');
  });

  it('超长命令截断到上限并报告省略字符数', () => {
    const command = 'a'.repeat(APPROVAL_COMMAND_MAX_CHARS + 25);
    const view = describeApprovalArgs('sandbox_exec', JSON.stringify({ command }));

    expect(view.kind).toBe('command');
    if (view.kind !== 'command') return;
    expect(view.command).toHaveLength(APPROVAL_COMMAND_MAX_CHARS);
    expect(view.truncated).toBe(true);
    expect(view.omittedChars).toBe(25);
  });

  it('command 不是字符串时回落 JSON 视图（原样显示，不猜）', () => {
    const view = describeApprovalArgs('sandbox_exec', JSON.stringify({ command: 42 }));

    expect(view.kind).toBe('json');
    if (view.kind !== 'json') return;
    expect(view.text).toContain('"command": 42');
  });
});

describe('describeApprovalArgs · sandbox_write_file', () => {
  it('路径单独给，内容只留首行 + 总字符数（后文绝不进视图）', () => {
    const content = '第一行是标题\n第二行是正文秘密\n第三行';
    const view = describeApprovalArgs(
      'sandbox_write_file',
      JSON.stringify({ path: '/home/sandbox/workspace/notes.md', content }),
    );

    expect(view.kind).toBe('write_file');
    if (view.kind !== 'write_file') return;
    expect(view.path).toBe('/home/sandbox/workspace/notes.md');
    expect(view.firstLine).toBe('第一行是标题');
    expect(view.contentChars).toBe(content.length);
    expect(view.hasMore).toBe(true);
    expect(view.firstLine).not.toContain('第二行');
  });

  it('单行内容不报「仅显示首行」', () => {
    const view = describeApprovalArgs(
      'sandbox_write_file',
      JSON.stringify({ path: '/home/sandbox/workspace/a.txt', content: '只有一行' }),
    );

    expect(view.kind).toBe('write_file');
    if (view.kind !== 'write_file') return;
    expect(view.firstLine).toBe('只有一行');
    expect(view.hasMore).toBe(false);
  });

  it('首行本身超长时截断并带省略号', () => {
    const content = 'b'.repeat(APPROVAL_FIRST_LINE_MAX_CHARS + 10);
    const view = describeApprovalArgs(
      'sandbox_write_file',
      JSON.stringify({ path: '/home/sandbox/workspace/big.json', content }),
    );

    expect(view.kind).toBe('write_file');
    if (view.kind !== 'write_file') return;
    expect(view.firstLine).toHaveLength(APPROVAL_FIRST_LINE_MAX_CHARS + 1);
    expect(view.firstLine.endsWith('…')).toBe(true);
    expect(view.hasMore).toBe(true);
    expect(view.contentChars).toBe(content.length);
  });

  it('缺少 content 时回落 JSON 视图', () => {
    const view = describeApprovalArgs(
      'sandbox_write_file',
      JSON.stringify({ path: '/home/sandbox/workspace/a.txt' }),
    );

    expect(view.kind).toBe('json');
  });
});

describe('describeApprovalArgs · 其余工具与坏入参', () => {
  it('普通工具维持美化 JSON', () => {
    const view = describeApprovalArgs('delete_document', '{"document_id": 42, "confirm": true}');

    expect(view.kind).toBe('json');
    if (view.kind !== 'json') return;
    expect(view.text).toContain('"document_id": 42');
    expect(view.text).toContain('\n');
  });

  it('解析不了的入参原样给出，不吞掉', () => {
    const view = describeApprovalArgs('delete_document', '{broken');

    expect(view.kind).toBe('json');
    if (view.kind !== 'json') return;
    expect(view.text).toBe('{broken');
  });

  it('空对象给可读占位', () => {
    const view = describeApprovalArgs('sandbox_exec', '{}');

    expect(view.kind).toBe('json');
    if (view.kind !== 'json') return;
    expect(view.text).toBe('（无参数）');
  });

  it('非对象入参（数组/字符串）回落 JSON 原样', () => {
    expect(describeApprovalArgs('sandbox_exec', '[1, 2]').kind).toBe('json');
    expect(describeApprovalArgs('sandbox_exec', '"ls"').kind).toBe('json');
  });
});
