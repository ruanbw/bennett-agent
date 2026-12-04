/**
 * 发送路径的库写入：一轮问答的两条记录必须在**同一个事务**里写入，失败时两条一起删。
 *
 * 这两件事此前只写在 `ChatProvider` 的 `useCallback` 里，而组件测试在 node 环境跑不了
 * （`ChatContainer.test.ts` 直接把 ChatProvider mock 掉）。这里用 `fake-indexeddb` 跑
 * 真实 Dexie：事务回滚这种语义只有真库能验证。
 */

import 'fake-indexeddb/auto';

import { beforeEach, describe, expect, it } from 'vitest';

import { db, deleteMessages } from '../db';
import { createPendingExchange, type PendingExchange } from './chat-persistence';

const SESSION_ID = 'sess_frontendtest0001';

const exchange = (overrides: Partial<PendingExchange> = {}): PendingExchange => ({
  sessionId: SESSION_ID,
  userMsgId: 'u1',
  assistantMsgId: 'a1',
  userText: '帮我看看这段代码',
  userCreatedAt: 1_000,
  assistantCreatedAt: 1_001,
  ...overrides,
});

beforeEach(async () => {
  await db.messages.clear();
  await db.sessions.clear();
  await db.syncMeta.clear();
});

describe('createPendingExchange', () => {
  it('写入用户提问与空白助手占位，返回写入前的消息数', async () => {
    const priorCount = await createPendingExchange(exchange());

    expect(priorCount).toBe(0);
    const rows = await db.messages.where('sessionId').equals(SESSION_ID).sortBy('createdAt');
    expect(rows.map((row) => [row.id, row.role])).toEqual([
      ['u1', 'user'],
      ['a1', 'assistant'],
    ]);
    // 助手占位必须是「干净的一轮」：任何残留都会让流式覆盖层与终态落库带上旧值
    expect(rows[1]).toMatchObject({
      content: '',
      thinking: '',
      thinkingMs: 0,
      toolCalls: [],
      stopped: false,
      clarification: null,
    });
  });

  it('第二轮的 priorCount 是已有消息数（首轮判定据此决定要不要生成标题）', async () => {
    await createPendingExchange(exchange());
    const priorCount = await createPendingExchange(
      exchange({ userMsgId: 'u2', assistantMsgId: 'a2', userCreatedAt: 2_000, assistantCreatedAt: 2_001 }),
    );

    expect(priorCount).toBe(2);
  });

  it('两条记录同进同退：第二条写失败时第一条也不留下', async () => {
    await db.messages.add({
      id: 'a1',
      sessionId: SESSION_ID,
      role: 'assistant',
      content: '占着 id',
      createdAt: 1,
    });

    await expect(createPendingExchange(exchange())).rejects.toThrow();
    // 事务回滚：否则库里会留下一条永远没有回复的用户消息
    expect(await db.messages.get('u1')).toBeUndefined();
  });

  it('发送失败时两条一起删掉（回滚后会话恢复原样）', async () => {
    await createPendingExchange(exchange());

    await deleteMessages(['u1', 'a1']);

    expect(await db.messages.where('sessionId').equals(SESSION_ID).count()).toBe(0);
  });
});
