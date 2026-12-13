import { describe, expect, it } from 'vitest';
import { createMessageQueue } from '@assistant-ui/react';

import { createComposerQueueAdapter, type QueueDispatchMessage } from './composer-queue';

const message = (text: string): QueueDispatchMessage => ({
  content: [{ type: 'text', text }],
});

const makeQueue = () => {
  const dispatched: string[] = [];
  const controller = createMessageQueue({
    run: (msg) => {
      dispatched.push((msg.content[0] as { text?: string }).text ?? '');
    },
  });
  return { controller, dispatched };
};

/**
 * ChatProvider 把 composer 的隐式发送接到 `queue.steer`（assistant-ui 对运行中的
 * 提交就是这么调的），但本应用的队列语义是 FIFO。这里直接对真实队列实现立契约：
 * steer 入口只许追加到普通队列。
 */
describe('createComposerQueueAdapter', () => {
  it('steer 追加到普通队列：生成中的隐式发送保持 FIFO', () => {
    const { controller, dispatched } = makeQueue();
    controller.notifyBusy();
    const adapter = createComposerQueueAdapter(controller);

    adapter.steer(message('排第一'));
    adapter.steer(message('排第二'));

    // 不占 steer 位：只有显式「立即发送」（adapter.move）才该跳队
    expect(controller.adapter.steerItems).toEqual([]);
    expect(controller.adapter.items.map((item) => item.prompt)).toEqual(['排第一', '排第二']);

    controller.notifyIdle();
    expect(dispatched).toEqual(['排第一']);
  });

  it('enqueue 同样追加到普通队列，并补齐 AppendMessage 的必填字段', () => {
    const { controller } = makeQueue();
    controller.notifyBusy();
    const adapter = createComposerQueueAdapter(controller);

    adapter.enqueue(message('普通入队'));

    expect(controller.adapter.items.map((item) => item.prompt)).toEqual(['普通入队']);
    expect(controller.adapter.steerItems).toEqual([]);
  });
});
