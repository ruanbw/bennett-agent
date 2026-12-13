/**
 * 自动命名的条件写：只覆盖「自己上次写下的那个标题」。
 *
 * 位置理由同 `session-list.ts`：判定规则是纯函数，能在 node 环境直接回归；
 * 真正的事务写库也收在这里，调用方只关心「这次到底写没写成」。
 */

import { db } from '../db';
import type { SessionRecord } from '../types';

/**
 * 晚到的自动标题是否可以落库。
 *
 * 自动命名是「先占位、再等模型」的两步异步写，中间可能过去好几秒。这段时间里用户
 * 可能已经手动重命名，也可能把会话删了。两种情况下都必须放弃这次写入：
 *   - 标题已经不等于「自己上次写下的值」= 用户改过，晚到的结果会把手动命名静默盖掉；
 *   - 行不存在或已是墓碑 = 一次迟到的标题写不该把删掉的会话复活。
 */
export function shouldApplySessionTitle(
  session: Pick<SessionRecord, 'title' | 'deleted'> | undefined,
  expectedTitle: string,
): boolean {
  if (!session || session.deleted) return false;
  return session.title === expectedTitle;
}

/**
 * 条件写入会话标题，返回是否真的写入了。
 *
 * 检查与写入必须在同一个 `modify` 回调里完成：Dexie 把它放进同一个读写事务，所以
 * 「读到旧标题」和「写新标题」之间插不进用户的重命名。先 get 再无条件 update 的写法
 * 正是要修的那个竞态。
 *
 * 不用 `modify` 的返回值判断是否写入：它返回的是命中的行数，回调返回 false 跳过时
 * 也照样计入。因此用 `applied` 记录真实写入，调用方据此决定要不要通知列表刷新。
 */
export async function applySessionTitle(
  sessionId: string,
  expectedTitle: string,
  nextTitle: string,
): Promise<boolean> {
  let applied = false;
  await db.sessions
    .where('id')
    .equals(sessionId)
    .modify((session) => {
      if (!shouldApplySessionTitle(session, expectedTitle)) return false;
      session.title = nextTitle;
      session.updatedAt = Date.now();
      applied = true;
    });
  return applied;
}
