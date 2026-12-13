/**
 * 自动命名条件写的行为锁。
 *
 * 纯判定在 node 环境直接跑；写库那一层用 `fake-indexeddb` 跑真 Dexie（与 `db/index.test.ts`
 * 同一套办法）——要锁的正是「检查与写入在同一个事务里」，mock 掉 db 测不到这个性质。
 */

import 'fake-indexeddb/auto';

import { beforeEach, describe, expect, it } from 'vitest';

import { db } from '../db';
import type { SessionRecord } from '../types';
import { DEFAULT_SESSION_TITLE } from './constants';
import { applySessionTitle, shouldApplySessionTitle } from './session-title';

const session = (id: string, extra: Partial<SessionRecord> = {}): SessionRecord => ({
  id,
  title: DEFAULT_SESSION_TITLE,
  createdAt: 1,
  updatedAt: 1,
  ...extra,
});

beforeEach(async () => {
  await db.sessions.clear();
});

describe('shouldApplySessionTitle', () => {
  it('会话行不存在时不写：一次迟到的标题写不该凭空建出新会话', () => {
    expect(shouldApplySessionTitle(undefined, '占位标题')).toBe(false);
  });

  it('墓碑不写：已删除的会话不该被晚到的标题复活', () => {
    expect(shouldApplySessionTitle(session('s1', { title: '占位标题', deleted: true }), '占位标题')).toBe(
      false,
    );
  });

  it('用户已经改名时不写：晚到的模型标题会把手动命名静默盖掉', () => {
    expect(shouldApplySessionTitle({ title: '用户命名' }, '占位标题')).toBe(false);
  });

  it('标题仍是预期值时写', () => {
    expect(shouldApplySessionTitle({ title: '占位标题' }, '占位标题')).toBe(true);
  });
});

describe('applySessionTitle', () => {
  it('标题匹配时写入新标题并返回 true', async () => {
    await db.sessions.add(session('s1'));

    expect(await applySessionTitle('s1', DEFAULT_SESSION_TITLE, '占位标题')).toBe(true);

    const row = await db.sessions.get('s1');
    expect(row?.title).toBe('占位标题');
    expect(row?.updatedAt).toBeGreaterThan(1);
  });

  it('两次写之间用户重命名：第二次跳过，手动命名保留', async () => {
    await db.sessions.add(session('s1'));

    // 第一次：占位标题
    expect(await applySessionTitle('s1', DEFAULT_SESSION_TITLE, '第一条消息')).toBe(true);
    // 标题请求还在等模型时，用户手动改名
    await db.sessions.update('s1', { title: '用户命名' });
    // 模型标题晚到：预期值已经对不上
    expect(await applySessionTitle('s1', '第一条消息', '模型标题')).toBe(false);

    expect((await db.sessions.get('s1'))?.title).toBe('用户命名');
  });

  it('占位写之前就改名：占位与模型标题两次写都跳过', async () => {
    await db.sessions.add(session('s1', { title: '用户命名' }));

    expect(await applySessionTitle('s1', DEFAULT_SESSION_TITLE, '第一条消息')).toBe(false);
    expect(await applySessionTitle('s1', '第一条消息', '模型标题')).toBe(false);

    expect((await db.sessions.get('s1'))?.title).toBe('用户命名');
  });

  it('会话已删除时不写回标题，墓碑保持删除状态', async () => {
    await db.sessions.add(session('s1', { title: '第一条消息', deleted: true }));

    expect(await applySessionTitle('s1', '第一条消息', '模型标题')).toBe(false);

    const row = await db.sessions.get('s1');
    expect(row?.title).toBe('第一条消息');
    expect(row?.deleted).toBe(true);
  });

  it('会话行不存在时返回 false', async () => {
    expect(await applySessionTitle('missing', DEFAULT_SESSION_TITLE, '模型标题')).toBe(false);
  });
});
