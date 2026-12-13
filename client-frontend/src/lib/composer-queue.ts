/**
 * composer 排队适配器的装配。
 *
 * ## 为什么 `steer` 也进普通队列
 *
 * assistant-ui 对生成中的 composer 发送走 `queue.steer`（external-thread：
 * `if (context.options?.steer ?? isRunning) queue.steer(...)`），那是「下一轮最先」的
 * 通道。本应用的队列语义是 FIFO：输入框承诺「本轮结束后依次发出」，只有用户显式点
 * 排队条上的「立即发送」才该跳队——那条路径走 `QueueItemPrimitive.Steer` →
 * `adapter.move(queueItemId, { lane: 'steer' })`，不经过这里。所以适配器把 `steer`
 * 重定向到 `enqueue`，让隐式发送与显式插队各归各的语义。
 *
 * 抽成纯函数是为了能测：ChatProvider 的装配是 React 层，仓库没有 DOM 测试栈。
 */

import type { MessageQueueController } from '@assistant-ui/react';

/**
 * 队列派发进 `onNew` 的消息形状。
 *
 * `useExternalStoreRuntime` 的 `onNew` 实参是 assistant-ui 的 `AppendMessage`（比我们
 * 这里声明的字段多得多：parentId / runConfig / metadata…），但发送路径上真正被
 * `onNew` 读的只有 `content`——`ChatProvider.onNew` 只取 text 部件拼正文。按实际
 * 消费的契约声明，调用处结构与实现解耦。
 */
export interface QueueDispatchMessage {
  content: ReadonlyArray<{ type: string; text?: string }>;
  attachments?: ReadonlyArray<{ id: string; name?: string; contentType?: string; type?: string }>;
}

type QueueAdapter = MessageQueueController['adapter'];
type QueueAdapterMessage = Parameters<QueueAdapter['enqueue']>[0];

/**
 * 装配后的适配器：两条发送入口只要求 composer 实际会传的字段，`AppendMessage`
 * 其余必填项（parentId / role / createdAt…）由装配层补齐。
 */
export type ComposerQueueAdapter = Omit<QueueAdapter, 'enqueue' | 'steer'> & {
  enqueue: (message: QueueDispatchMessage) => void;
  steer: (message: QueueDispatchMessage) => void;
};

/**
 * 装配交给 runtime 的队列适配器：保留 controller 的全部能力，只改写两条发送入口。
 *
 * enqueue/steer 都补齐 `AppendMessage` 的必填字段：composer.send 的直连路径由
 * assistant-ui 的 composerQueue 包装补齐过，这里兜住其余调用入口。
 */
export function createComposerQueueAdapter(
  controller: MessageQueueController
): ComposerQueueAdapter {
  const toAdapterMessage = (message: QueueDispatchMessage): QueueAdapterMessage =>
    ({
      ...message,
      parentId: null,
      sourceId: null,
      role: 'user',
      attachments: message.attachments ?? [],
      createdAt: new Date(),
      metadata: { custom: {} },
      runConfig: {},
    }) as QueueAdapterMessage;

  return {
    ...controller.adapter,
    enqueue: (message) => controller.adapter.enqueue(toAdapterMessage(message)),
    // composer 的隐式发送（生成中的 Enter / 点发送）必须保持 FIFO；显式「立即发送」
    // 走消息队列条的 `adapter.move(..., { lane: 'steer' })`，不经过这个方法。
    steer: (message) => controller.adapter.enqueue(toAdapterMessage(message)),
  };
}
