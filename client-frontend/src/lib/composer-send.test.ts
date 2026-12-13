import { describe, expect, it } from 'vitest';

import {
  PENDING_APPROVAL_TOOLTIP,
  resolveComposerSendDisabled,
  resolveNewMessageBlock,
  resolveSendGate,
} from './composer-send';

const gate = (overrides: Partial<Parameters<typeof resolveSendGate>[0]> = {}) =>
  resolveSendGate({ contextLocked: false, attachmentCount: 0, isEmpty: false, ...overrides });

describe('resolveSendGate', () => {
  it('有内容且无阻塞时可发送', () => {
    expect(gate()).toEqual({ disabled: false, tooltip: '发送消息' });
  });

  it('空输入禁用发送，并提示先输入', () => {
    expect(gate({ isEmpty: true })).toEqual({ disabled: true, tooltip: '输入内容后发送' });
  });

  it('只带附件、没有文字也能发送', () => {
    expect(gate({ attachmentCount: 1, isEmpty: true })).toEqual({
      disabled: false,
      tooltip: '发送消息',
    });
  });

  it('附件上传失败时禁用：先移除，不能把少文件的消息发出去', () => {
    expect(gate({ attachmentCount: 1, attachmentError: true })).toEqual({
      disabled: true,
      tooltip: '有附件上传失败，请移除后重试',
    });
  });

  it('附件超过单条上限时禁用，并说清上限', () => {
    expect(gate({ attachmentCount: 7, attachmentLimit: 6 })).toEqual({
      disabled: true,
      tooltip: '一条消息最多 6 个附件，请先移除多余的',
    });
    expect(gate({ attachmentCount: 6, attachmentLimit: 6 }).disabled).toBe(false);
  });

  it('上下文锁优先于附件与空输入', () => {
    expect(gate({ contextLocked: true, attachmentCount: 1, isEmpty: true })).toEqual({
      disabled: true,
      tooltip: '本会话上下文已满，请新建会话',
    });
  });

  it('插队模式下生成中的发送不禁用，提示改成排队口径', () => {
    expect(gate({ queueInsert: true, isRunning: true })).toEqual({
      disabled: false,
      tooltip: '发送并排入队列，本轮结束后依次发出',
    });
  });

  it('插队模式空闲时的发送就是普通发送：文案不变', () => {
    expect(gate({ queueInsert: true, isRunning: false })).toEqual({
      disabled: false,
      tooltip: '发送消息',
    });
  });

  it('插队模式的硬闸门不变：上下文锁、空输入、附件失败仍然禁用', () => {
    expect(gate({ queueInsert: true, isRunning: true, isEmpty: true })).toEqual({
      disabled: true,
      tooltip: '输入内容后发送',
    });
    expect(gate({ queueInsert: true, isRunning: true, attachmentError: true, attachmentCount: 1 })).toEqual({
      disabled: true,
      tooltip: '有附件上传失败，请移除后重试',
    });
    expect(gate({ queueInsert: true, isRunning: true, contextLocked: true })).toEqual({
      disabled: true,
      tooltip: '本会话上下文已满，请新建会话',
    });
  });

  it('普通模式下生成中不受 sendGate 影响（runtime 另有判定），文案保持原样', () => {
    expect(gate({ isRunning: true })).toEqual({ disabled: false, tooltip: '发送消息' });
  });

  it('待审批时禁用发送，并说明先去处理卡片', () => {
    // 卡片浮在输入框上方；不禁用的话用户会先打一句、再被 onNew 拦回来
    expect(gate({ pendingApproval: true })).toEqual({
      disabled: true,
      tooltip: '请先处理待审批的工具调用',
    });
  });

  it('审批优先于附件与空输入，但让位于上下文锁', () => {
    expect(gate({ pendingApproval: true, attachmentCount: 1, isEmpty: true })).toEqual({
      disabled: true,
      tooltip: PENDING_APPROVAL_TOOLTIP,
    });
    expect(gate({ pendingApproval: true, contextLocked: true })).toEqual({
      disabled: true,
      tooltip: '本会话上下文已满，请新建会话',
    });
  });

  it('插队模式也挡：待审批不是「生成中」，排队不解决它', () => {
    expect(gate({ pendingApproval: true, queueInsert: true, isRunning: false })).toEqual({
      disabled: true,
      tooltip: PENDING_APPROVAL_TOOLTIP,
    });
  });
});

/**
 * runtime 层发送闸门：assistant-ui 在 composer.send 开头就按它返回，队列适配器
 * 挂得再对也救不回来。用例钉住「什么情况下放行 / 锁住」。
 */
describe('resolveComposerSendDisabled', () => {
  const disabled = (overrides: Partial<Parameters<typeof resolveComposerSendDisabled>[0]> = {}) =>
    resolveComposerSendDisabled({
      isRunning: false,
      queueInsert: false,
      contextLocked: false,
      pendingApproval: false,
      ...overrides,
    });

  it('空闲时放行', () => {
    expect(disabled()).toBe(false);
  });

  it('生成中按偏好分流：插入排队放行（消息进队列），阻塞档锁住', () => {
    expect(disabled({ isRunning: true, queueInsert: true })).toBe(false);
    expect(disabled({ isRunning: true, queueInsert: false })).toBe(true);
  });

  it('插队模式只在生成中起作用：空闲时与普通模式一致', () => {
    expect(disabled({ queueInsert: true })).toBe(false);
  });

  it('上下文锁是硬闸门，插队模式也不放行', () => {
    expect(disabled({ contextLocked: true })).toBe(true);
    expect(disabled({ contextLocked: true, isRunning: true, queueInsert: true })).toBe(true);
  });

  it('待审批是硬闸门，插队模式也不放行', () => {
    expect(disabled({ pendingApproval: true })).toBe(true);
    expect(disabled({ pendingApproval: true, isRunning: true, queueInsert: true })).toBe(true);
  });
});

/**
 * `onNew` 的发送门：组件在 node 环境测不了（仓库没有 jsdom），判定与文案都在这个
 * 纯函数里，用例钉住的是「什么情况下拦、拦的时候说什么」。
 */
describe('resolveNewMessageBlock', () => {
  const block = (overrides: Partial<Parameters<typeof resolveNewMessageBlock>[0]> = {}) =>
    resolveNewMessageBlock({ isRunning: false, hasPendingApproval: false, queueInsert: false, ...overrides });

  it('一切正常时放行', () => {
    expect(block()).toBeNull();
  });

  it('仍有未处理审批时拦住新提问，并给出「先处理哪张卡片」的提示', () => {
    const result = block({ hasPendingApproval: true });

    expect(result?.message).toBe(PENDING_APPROVAL_TOOLTIP);
    // 提示必须说清出路：批准 / 拒绝 / 点 × 放弃这一轮。只说「不能发」等于让用户卡住
    expect(result?.notice).toContain('批准');
    expect(result?.notice).toContain('×');
  });

  it('审批优先于「生成中」：两条判定不会同时成立，顺序写死在这里', () => {
    expect(block({ hasPendingApproval: true, isRunning: true })?.message).toBe(
      PENDING_APPROVAL_TOOLTIP,
    );
  });

  it('生成中照旧拦（不额外给提示：composer 会恢复草稿）', () => {
    expect(block({ isRunning: true })).toEqual({ message: '已有回复正在生成', notice: null });
  });

  it('插队模式下生成中不拦：消息进队列，走不到这里', () => {
    expect(block({ isRunning: true, queueInsert: true })).toBeNull();
  });

  it('插队模式仍拦待审批：队列不会替用户做审批决定', () => {
    expect(block({ hasPendingApproval: true, queueInsert: true })?.message).toBe(
      PENDING_APPROVAL_TOOLTIP,
    );
  });
});
