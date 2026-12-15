/**
 * 跨设备同步引擎：把本机变更推上去、把服务端变更拉下来。
 *
 * ## 形状
 *
 * 一个模块级单例，不依赖 React：登录后 `startSync(userId)`，登出时 `stopSync()`。
 * 状态通过订阅暴露给 UI（`subscribeStatus` / `subscribeApplied`），React 只做展示。
 *
 * 循环长这样：
 *
 *   push 掉所有 pending → pull（可见时长轮询 25s；隐藏时立即返回）
 *        ↑                                   │
 *        └──────────── has_more 就继续 ────────┘
 *
 * ## 三条必须守住的规则
 *
 * 1. **远端写入不能触发本地标记**。应用拉下来的行必须走 `runSyncInternal`，否则会被
 *    表级 hook 标成 pending，然后又被推上去 —— 拉/推无限循环。
 * 2. **pending 的行不许被拉到的东西覆盖**（见 `shouldApplyRemote`）。本机还有没推上去
 *    的内容时，服务端那份是旧的。
 * 3. **失败要能被看见**。连续失败只在 console 里打日志等于没发生：`status.lastError`、
 *    `status.rejected` 与 `status.rejectedReason` 都会挂到侧边栏的同步面板上，面板同时
 *    提供「立即同步」与「重新上传被拒内容」两个恢复入口（`retryNow` / `retryRejected`）。
 *
 * ## 为什么不是「每次写库都推一次」
 *
 * 流式生成期间 `saveProgress` 每 800ms 写一次助手消息。按写入触发推送会把中间态反复
 * 上传；所以表级 hook 只负责**打标记**，推送由明确的时机触发：一轮结束、标签页隐藏、
 * 恢复在线、启动、以及用户改动会话（重命名/置顶/删除）。
 */

import { db, runSyncInternal } from '../../db';
import type { MessageRecord, SessionRecord } from '../../types';
import { notifySessionsChanged } from '../multi-tab';
import { type PullResponse, type PushResponse, pullRows, pushRows, SyncHttpError } from './api';
import { retryDelayMs } from '../retry-after';
import {
  PULL_TIMEOUT_RETRY_MS,
  createTimeoutStreak,
  isPullTimeout,
} from './long-poll';
import {
  CURSOR_RESET_DELAY_MS,
  SyncCursorLoopError,
  createCursorResetGuard,
} from './cursor-reset';
import {
  PUSH_BATCH_MAX_BYTES,
  buildPushBatch,
  fromConversationRow,
  fromMessageRow,
  shouldApplyRemote,
  type PushBatch,
} from './mapping';
// 只取运行时函数；status-view 对 engine 只有 `import type`，不构成运行时循环依赖
import { describeSyncFailure } from './status-view';

/** 本地连续写入（标题占位 → 标题定稿 → 终态落库）合并成一个推送窗口。 */
const PUSH_DEBOUNCE_MS = 400;
/** 单次 push 的行数上限，与后端 `SYNC_PUSH_MAX_ROWS`（默认 200）留余量。 */
const PUSH_BATCH_ROWS = 150;
/** 单次 pull 每个数据流的行数上限；服务端还会按字节再截一次。 */
const PULL_LIMIT = 300;
/** 长轮询挂起时长，需小于后端默认 25s 以便「无变化」时也能按期返回。 */
const LONG_POLL_SECONDS = 25;
const RETRY_MIN_MS = 2_000;
const RETRY_MAX_MS = 60_000;
const CURSOR_KEY = 'cursor';
const BACKFILL_KEY = 'backfill';

export interface SyncStatus {
  /** 引擎是否在跑（登录后 true）。 */
  running: boolean;
  /** 本机**还会重试**的待推送行数（会话 + 消息）。被拒收的另算在 `rejected`。 */
  pending: number;
  /** 被服务端明确拒绝、停在那里的行数（超长 / 超配额）。 */
  rejected: number;
  /** 最近一次拒绝原因码（`too_large` / `quota_exceeded` / `conversation_missing`）。 */
  rejectedReason: string | null;
  /** 推送请求是否在飞：面板据此说「正在上传」而不是「等待上传」。 */
  syncing: boolean;
  /** 最近一次失败的可读原因；成功一轮后清空。 */
  lastError: string | null;
  /** 最近一次成功同步完成的时间（毫秒）；从未成功过为 null。 */
  lastSyncedAt: number | null;
  /**
   * 浏览器报告网络断开（`navigator.onLine === false`）。
   *
   * 与 `lastError` 分开：断网不是「同步失败」，它没有需要用户排查的原因，恢复后会自动
   * 继续。混成一句「同步失败」会让用户以为数据出问题了，还会让他去点「立即同步」——
   * 那在断网时只会再失败一次。
   */
  offline?: boolean;
  /**
   * 本次会话里有多少行本机修改被服务器上更新版本覆盖（推送被判 `stale`）。
   *
   * `stale` 的处理是「标 synced + 一次全量重拉」，本机那次修改就此丢掉（服务端版本才是
   * 权威）。静默丢弃是最糟的失败方式（用户以为改上去了），所以单独计数给面板显示。
   */
  superseded?: number;
}

const IDLE_STATUS: SyncStatus = {
  running: false,
  pending: 0,
  rejected: 0,
  rejectedReason: null,
  syncing: false,
  lastError: null,
  lastSyncedAt: null,
  offline: false,
  superseded: 0,
};

let status: SyncStatus = { ...IDLE_STATUS };
const statusListeners = new Set<() => void>();
const appliedListeners = new Set<(sessionIds: string[]) => void>();

let userId: string | null = null;
let started = false;
/** 每次 start/stop 递增：所有 async 结果回来时先核对它，避免旧循环写新账号的数据。 */
let generation = 0;
let cursor: string | null = null;
let pushTimer: ReturnType<typeof setTimeout> | null = null;
let retryTimer: ReturnType<typeof setTimeout> | null = null;
let backoffMs = RETRY_MIN_MS;
/** 长轮询超时的连续计数：单次静默重试，连续多次才染色（见 long-poll.ts）。 */
const pullTimeouts = createTimeoutStreak();
/** 游标连续失效的守卫：超过阈值就停下来报错，而不是无限「拉→410→全量拉」（见 cursor-reset.ts）。 */
const cursorResets = createCursorResetGuard();
let pumpRunning = false;
let pushInFlight: Promise<number> | null = null;
/** 推送在飞计数：并发调用共享同一个 Promise，但每个调用方都必须配平自己的 +1/-1。 */
let pushActivity = 0;

// ---------------------------------------------------------------------
// 订阅
// ---------------------------------------------------------------------

export function getStatus(): SyncStatus {
  return status;
}

/**
 * 把 pull 游标的数字部分读成服务端历史重建用的 `sync_head`（用户级同步 head，
 * 与 `sync_counter.version` 同源）。游标对客户端本是不透明字符串，这里只在
 * 形状正好是 `v1:<非负整数>` 时取数字部分——格式将来变了读不出就回 null，
 * 对话请求随之不带 `sync_head` 并回落回放，不会因为版本错位误触发重建。
 */
export function syncHeadFromCursor(value: string | null): number | null {
  if (!value) return null;
  const match = /^v1:(\d+)$/.exec(value.trim());
  if (!match) return null;
  const head = Number(match[1]);
  return Number.isSafeInteger(head) ? head : null;
}

/**
 * 当前引擎已知的同步 head（内存里的 pull 游标数字部分）。
 * 引擎尚未从库里读到游标（刚启动）时为 null——对话请求就不带这个字段，
 * 服务端按「无 sync_head」走回放，行为与老客户端一致。
 */
export function getSyncHead(): number | null {
  return syncHeadFromCursor(cursor);
}

export function subscribeStatus(listener: () => void): () => void {
  statusListeners.add(listener);
  return () => {
    statusListeners.delete(listener);
  };
}

/** 同标签页的「拉到了新内容」通知。跨标签页的走 `notifySessionsChanged`。 */
export function subscribeApplied(listener: (sessionIds: string[]) => void): () => void {
  appliedListeners.add(listener);
  return () => {
    appliedListeners.delete(listener);
  };
}

function setStatus(patch: Partial<SyncStatus>): void {
  status = { ...status, ...patch };
  for (const listener of [...statusListeners]) listener();
}

// ---------------------------------------------------------------------
// 生命周期
// ---------------------------------------------------------------------

export function startSync(id: string): void {
  if (started && userId === id) return;
  stopSync();
  userId = id;
  started = true;
  generation += 1;
  const gen = generation;
  setStatus({ running: true, lastError: null, offline: !isOnline() });
  attachBrowserListeners();

  void (async () => {
    try {
      const storedCursor = await loadCursor(id);
      if (!isCurrent(gen)) return;
      cursor = storedCursor;
      await backfillIfNeeded(id);
      if (!isCurrent(gen)) return;
      await refreshQueue();
      if (!isCurrent(gen)) return;
      void pump(gen);
    } catch (err) {
      if (isCurrent(gen)) reportError(err);
    }
  })();
}

export function stopSync(): void {
  started = false;
  generation += 1;
  userId = null;
  cursor = null;
  if (pushTimer !== null) clearTimeout(pushTimer);
  if (retryTimer !== null) clearTimeout(retryTimer);
  pushTimer = null;
  retryTimer = null;
  backoffMs = RETRY_MIN_MS;
  pullTimeouts.reset();
  cursorResets.reset();
  detachBrowserListeners();
  setStatus({ ...IDLE_STATUS });
}

function isCurrent(gen: number): boolean {
  return started && generation === gen;
}

function isVisible(): boolean {
  return typeof document === 'undefined' || document.visibilityState !== 'hidden';
}

/**
 * 浏览器是否认为自己在线。
 *
 * 拿不到 `navigator`（SSR / 测试环境）时按**在线**处理：那只是「不知道」，不是断网证据；
 * 猜成离线会让同步在正常环境里静默停摆。
 */
function isOnline(): boolean {
  if (typeof navigator === 'undefined') return true;
  return navigator.onLine !== false;
}

// ---------------------------------------------------------------------
// 浏览器事件
// ---------------------------------------------------------------------

function onVisibilityChange(): void {
  if (!started) return;
  if (isVisible()) {
    // 回到前台：先补推（隐藏期间的写入可能还没上去），再继续长轮询
    requestPush(0);
    void pump(generation);
  }
}

function onOffline(): void {
  if (!started) return;
  // 断网期间不要继续打：请求必然失败，还会把「同步失败」染到面板上。
  // 定时器也清掉，等 `online` 事件重新排队（隐藏标签页里 setTimeout 本就不准）。
  if (pushTimer !== null) clearTimeout(pushTimer);
  if (retryTimer !== null) clearTimeout(retryTimer);
  pushTimer = null;
  retryTimer = null;
  setStatus({ offline: true, lastError: null });
}

function onOnline(): void {
  if (!started) return;
  backoffMs = RETRY_MIN_MS;
  // 网络状态刚变过：之前的超时不再代表当前网络，重新按「偶发」计数
  pullTimeouts.reset();
  setStatus({ offline: false });
  requestPush(0);
  void pump(generation);
}

function attachBrowserListeners(): void {
  if (typeof document !== 'undefined') document.addEventListener('visibilitychange', onVisibilityChange);
  if (typeof window !== 'undefined') {
    window.addEventListener('online', onOnline);
    window.addEventListener('offline', onOffline);
  }
}

function detachBrowserListeners(): void {
  if (typeof document !== 'undefined') document.removeEventListener('visibilitychange', onVisibilityChange);
  if (typeof window !== 'undefined') {
    window.removeEventListener('online', onOnline);
    window.removeEventListener('offline', onOffline);
  }
}

// ---------------------------------------------------------------------
// 触发
// ---------------------------------------------------------------------

/** 请求一次推送（合并窗口）。引擎没在跑时是空操作。 */
export function requestPush(delayMs: number = PUSH_DEBOUNCE_MS): void {
  if (!started) return;
  if (pushTimer !== null) clearTimeout(pushTimer);
  pushTimer = setTimeout(() => {
    pushTimer = null;
    void kickPush();
  }, delayMs);
}

/** 请求一次拉取（例如切换会话、回前台）。 */
export function requestPull(): void {
  if (!started) return;
  void pump(generation);
}

async function kickPush(): Promise<void> {
  const gen = generation;
  try {
    await pushUntilDrained(gen);
    if (isCurrent(gen)) await refreshQueue();
  } catch (err) {
    if (!isCurrent(gen)) return;
    reportError(err);
    scheduleRetry(gen, err);
  }
}

// ---------------------------------------------------------------------
// 主循环
// ---------------------------------------------------------------------

async function pump(gen: number): Promise<void> {
  if (pumpRunning || !isCurrent(gen)) return;
  // 断网时不发请求：pull 是 25s 长轮询，失败要等超时/拒绝；等 `online` 事件再继续
  if (!isOnline()) return;
  pumpRunning = true;
  // 出错时要能区分「卡在长轮询」与「推不上去」：只有前者允许静默重试
  let phase: 'push' | 'pull' = 'push';
  try {
    while (isCurrent(gen)) {
      phase = 'push';
      await pushUntilDrained(gen);
      if (!isCurrent(gen)) return;

      phase = 'pull';
      const hasMore = await pullOnce(gen, isVisible() ? LONG_POLL_SECONDS : 0);
      if (!isCurrent(gen)) return;
      if (hasMore) continue;
      // 隐藏时不长轮询：挂起一个 25s 的请求只会在切回来时立刻作废
      if (!isVisible()) return;
      // 成功走过一轮：清掉错误与退避
      backoffMs = RETRY_MIN_MS;
      if (status.lastError !== null) setStatus({ lastError: null });
    }
  } catch (err) {
    if (!isCurrent(gen)) return;

    /*
      长轮询超时 ≠ 同步失败。

      pull 是 25s 的长轮询，客户端给 40s；超过 40s 的典型原因是浏览器把标签页冻结/节流了
      （定时器在冻结期间不走，恢复时立刻到期），而不是服务器挂了——真正的断网/服务端不可达
      会很快抛 TypeError 或拿到 5xx。把单次超时染红状态面板会误报「同步失败」，用户以为数据
      没保存，而下一轮轮询其实就成功了。连续多次才值得上报（见 lib/sync/long-poll.ts）。
    */
    if (phase === 'pull' && isPullTimeout(err) && !pullTimeouts.record()) {
      console.info('同步长轮询超时，静默重试（多半是标签页被冻结或网络栈卡顿）');
      // 固定短延迟重试：超时不该放大退避，否则冻结几次后同步就慢到形同停摆
      scheduleTimeoutRetry(gen);
      return;
    }

    reportError(err);
    scheduleRetry(gen, err);
  } finally {
    pumpRunning = false;
    // 旧世代结束（换账号/登出）时，新世代的 pump 可能因为 pumpRunning 被吞掉。
    // 这里补一次：宁可多跑一次 pump（它自己会判 isCurrent），也不要让同步静默停摆。
    if (started && generation !== gen) void pump(generation);
  }
}

/** 服务端 `Retry-After` 最多听 5 分钟：异常大的头不能把同步挂死，但 17s 这类要照等。 */
const RETRY_AFTER_MAX_MS = 5 * 60_000;

function scheduleRetry(gen: number, err: unknown): void {
  if (!isRetryable(err) || !isCurrent(gen)) return;
  if (retryTimer !== null) clearTimeout(retryTimer);
  const retryAfterSeconds = err instanceof SyncHttpError ? err.retryAfterSeconds : null;
  const delay = retryDelayMs(retryAfterSeconds, backoffMs, RETRY_AFTER_MAX_MS);
  backoffMs = Math.min(backoffMs * 2, RETRY_MAX_MS);
  retryTimer = setTimeout(() => {
    retryTimer = null;
    void pump(gen);
  }, delay);
}

/**
 * 长轮询超时后的重试：固定短延迟，**不碰退避**。
 *
 * 走 `scheduleRetry` 会让 backoff 每次翻倍：标签页被冻结几次之后就变成 60s 才发一次
 * 请求，用户切回来看到「已同步」却再也不同步了。超时只是这一跳卡住，短暂停顿即可。
 */
function scheduleTimeoutRetry(gen: number): void {
  if (!isCurrent(gen)) return;
  if (retryTimer !== null) clearTimeout(retryTimer);
  retryTimer = setTimeout(() => {
    retryTimer = null;
    void pump(gen);
  }, PULL_TIMEOUT_RETRY_MS);
}

/** 4xx 里除了游标/限流都是「请求本身不对」：重试只会一直撞同一面墙。 */
function isRetryable(err: unknown): boolean {
  // 游标循环守卫的结论是「停止自动重试」：它不是网络故障，再 scheduleRetry 只会
  // 重入 pump、再次 giveup，把「停下来」变成另一种无限重试。
  if (err instanceof SyncCursorLoopError) return false;
  if (err instanceof SyncHttpError) return !err.isFatal;
  return true;
}

function reportError(err: unknown): void {
  // 面板上显示的是翻译后的中文结论，不是 `err.message`：长轮询超时会拿到英文
  // 「signal timed out」，HTTP 失败会漏出「HTTP 500」，两种都不告诉用户能做什么。
  console.warn('同步失败:', err);
  // 已经确认断网时别把这次失败写进面板：原因就摆在那儿，写成「同步失败」只会让人去点
  // 「立即同步」再失败一次。
  if (!isOnline()) {
    setStatus({ offline: true, lastError: null });
    return;
  }
  setStatus({ lastError: describeSyncFailure(err) });
}

// ---------------------------------------------------------------------
// push
// ---------------------------------------------------------------------

async function pushUntilDrained(gen: number): Promise<number> {
  let total = 0;
  // 轮数上限只是兜底：正常情况下每轮要么推进、要么把行标成 error，不会原地打转。
  // 有它的话，将来任何一种新的拒绝原因都不可能把整条同步链路卡死在这里。
  for (let round = 0; round < 50 && isCurrent(gen); round += 1) {
    const pushed = await pushBatch();
    total += pushed;
    if (pushed === 0) break;
  }
  return total;
}

/**
 * 推一批。返回本批处理的行数；0 表示没有待推内容。
 *
 * 并发调用共享同一个在飞 Promise：长轮询唤醒、用户操作、可见性事件可能同时想推，
 * 各推一批会互相把对方的行重复发一遍。
 */
async function pushBatch(): Promise<number> {
  if (pushInFlight !== null) return pushInFlight;
  // 断网：本机行原样留着，恢复后由 `online` 事件重新排队
  if (!isOnline()) return 0;
  beginPushActivity();
  pushInFlight = (async () => {
    try {
      return await pushBatchOnce(PUSH_BATCH_ROWS, PUSH_BATCH_MAX_BYTES);
    } catch (err) {
      if (!(err instanceof SyncHttpError) || !err.isTooLarge) throw err;
      /*
        请求体超过服务端上限（413）。原样重放会组出一模一样的批次（行数与字节预算都没变），
        所以把两者一起砍半再试一次。`isFatal` 已把 413 归为可重试，即使这次又失败，退避
        重试还会再来；但重试读到的仍是同一批行，所以“砍半”是唯一能推进的动作。
      */
      console.warn('推送请求体超过服务端上限，砍半重试一次:', err.message);
      return await pushBatchOnce(
        Math.max(1, Math.floor(PUSH_BATCH_ROWS / 2)),
        Math.max(1, Math.floor(PUSH_BATCH_MAX_BYTES / 2)),
      );
    }
  })();
  try {
    return await pushInFlight;
  } finally {
    pushInFlight = null;
    endPushActivity();
  }
}

async function pushBatchOnce(limit: number, maxBytes: number): Promise<number> {
  const [sessions, messages] = await readPending();
  const batch = buildPushBatch(sessions, messages, limit, maxBytes);
  if (batch.conversations.length === 0 && batch.messages.length === 0) return 0;

  const response = await pushRows({
    conversations: batch.conversations,
    messages: batch.messages,
  });
  if (await ackPush(batch, response)) await forceFullResync();
  return batch.conversations.length + batch.messages.length;
}

function beginPushActivity(): void {
  pushActivity += 1;
  if (pushActivity === 1) setStatus({ syncing: true });
}

function endPushActivity(): void {
  pushActivity = Math.max(0, pushActivity - 1);
  if (pushActivity === 0) setStatus({ syncing: false });
}

async function readPending(): Promise<[SessionRecord[], MessageRecord[]]> {
  return db.transaction('r', db.sessions, db.messages, async () => {
    // 必须 limit：`backfillIfNeeded` 与 410 之后的 `markAllPending` 会把**整库**标成
    // pending，不带上限的话一次就会把整个 IndexedDB 读进内存再排序（移动端/低内存标签页
    // 直接 OOM，同步就不工作）。取两批的量：让「本批推不完也没关系」的那一半留给下一轮，
    // 同时也给 `buildPushBatch` 留出「会话被截断时仍有足够消息可挑」的余量。
    const sessions = await db.sessions
      .where('syncState')
      .equals('pending')
      .limit(PUSH_BATCH_ROWS * 2)
      .toArray();
    const messages = await db.messages
      .where('syncState')
      .equals('pending')
      .limit(PUSH_BATCH_ROWS * 2)
      .toArray();
    return [sessions, messages] as [SessionRecord[], MessageRecord[]];
  });
}

/**
 * 处理服务端的逐行结果。
 *
 * - 接受 → 标 synced；
 * - `stale` / `not_owned` / `conversation_deleted` → 也标 synced：这几行服务端已有
 *   更新版本或本来就不该存在，重试永远不会成功；
 * - `conversation_missing` → 消息留着 pending，把会话重新标 pending（下一批先推会话）；
 * - 其余（`too_large` / `quota_exceeded`）→ 标 error 并计数，重试没有意义。
 *
 * 返回值：本批是否出现了「本地视图与服务端已经分叉」的拒绝（`stale` /
 * `conversation_deleted`）。调用方据此做一次全量重同步，见 `forceFullResync`。
 */
async function ackPush(batch: PushBatch, response: PushResponse): Promise<boolean> {
  const rejections = new Map(response.rejected.map((row) => [`${row.kind}:${row.id}`, row.reason]));
  let rejectedRows = 0;
  let rejectionReason: string | null = null;
  let diverged = false;

  await runSyncInternal(async () => {
    for (const row of batch.conversations) {
      const reason = rejections.get(`conversation:${row.id}`);
      if (reason === 'stale' || reason === 'conversation_deleted') diverged = true;
      if (await settleRow('conversation', row.id, row.client_rev, reason)) {
        rejectedRows += 1;
        rejectionReason ??= reason ?? null;
      }
    }
    for (const row of batch.messages) {
      const reason = rejections.get(`message:${row.id}`);
      if (reason === 'stale' || reason === 'conversation_deleted') diverged = true;
      if (reason === 'conversation_missing') {
        const conversationRejected = rejections.get(`conversation:${row.conversation_id}`);
        const conversation = await db.sessions.get(row.conversation_id);
        if (!conversationRejected && conversation && !conversation.deleted) {
          // 会话在本批里没带上去（被截断或在写库后才出现）：下一批先推会话，消息保持 pending。
          await db.sessions.update(row.conversation_id, { syncState: 'pending' });
          continue;
        }
        // 会话根本不存在（或已被服务端判死）：这条消息永远不会成功，停下来并报错，
        // 否则每轮都会「标 pending → 再被判 missing」，形成死循环。
        await db.messages.update(row.id, { syncState: 'error', syncError: reason });
        rejectedRows += 1;
        rejectionReason ??= reason;
        continue;
      }
      if (await settleRow('message', row.id, row.client_rev, reason)) {
        rejectedRows += 1;
        rejectionReason ??= reason ?? null;
      }
    }
  });

  // 只记原因，数量由 `refreshQueue` 从库里重算——增量计数在「同一行被重新标记」时
  // 会漂移，而重算永远不会。
  if (rejectionReason !== null) setStatus({ rejectedReason: rejectionReason });
  return diverged;
}

/**
 * 结算一行。返回该行是否停在 error。
 *
 * **必须先核对修订号**：`pushBatch` 读的是快照，HTTP 往返期间用户完全可能又改了这行
 * （保存完整回答、重命名、甚至删掉它）。按 id 无条件写 `synced` 会把那次改动标成
 * 「已同步」，而它其实从没发出去过——本地与服务端从此永久不一致，且因为本地修订号
 * 更大，拉取也不会把它改回来。删会话就是这么丢的。
 */
async function settleRow(
  kind: 'conversation' | 'message',
  id: string,
  pushedRev: number,
  reason: string | undefined,
): Promise<boolean> {
  const table = kind === 'conversation' ? db.sessions : db.messages;
  const local = await table.get(id);
  if (!local) return false;
  if ((local.clientRev ?? 0) !== pushedRev) {
    // 在途期间又改过：保持 pending，下一批会把更新的版本推上去。
    return false;
  }
  if (reason === undefined || reason === 'stale' || reason === 'not_owned' || reason === 'conversation_deleted') {
    // 顺带清掉上一次的拒收原因：这一行已经不再停在 error 了。
    await table.update(id, { syncState: 'synced', syncError: null });
    if (reason === 'stale') {
      // 服务端有更新的修订号：这一行本机修改已经开始被服务端版本覆盖（由
      // `forceFullResync` 重拉）。不静默吞掉——否则用户完全无从得知自己改的内容没上去。
      setStatus({ superseded: (status.superseded ?? 0) + 1 });
    }
    if (reason !== undefined) {
      console.warn(`同步行被服务端忽略 (${kind}=${id} reason=${reason})`);
    }
    return false;
  }
  await table.update(id, { syncState: 'error', syncError: reason ?? null });
  console.warn(`同步行被服务端拒绝 (${kind}=${id} reason=${reason})`);
  return true;
}

// ---------------------------------------------------------------------
// pull
// ---------------------------------------------------------------------

/** 返回是否还有下一页。 */
async function pullOnce(gen: number, timeoutSeconds: number): Promise<boolean> {
  let page: PullResponse;
  //: 本次请求实际使用的游标（可能被 410 重置或全量重同步改过，见下面的写入判定）。
  let requestedCursor: string | null = cursor;
  // 本次 pullOnce 是否走过游标重置恢复（410 → 清游标 → 从头重拉）。恢复后的那次
  // 成功拉取不能清零连续失效计数：否则下一次 410 又从第 1 次开始，守卫永远到不了
  // giveup，服务端一直判游标无效时就会无限「410 → 全量重拉」。
  let recoveredFromReset = false;
  // 游标失效一次就重拉；连续失效累计到阈值后停下（见 cursor-reset.ts）。
  // 循环放在这里而不是让 pump 反复重入：pump 的 4xx 分类把 410 当「可恢复」，
  // 重入只会把「拉→410→全量拉」的节奏摊到多轮里，仍然是一次次白打请求。
  for (;;) {
    // 记下这次请求用的是哪个游标：响应回来时若 `cursor` 已被别处改过（见下面的
    // `forceFullResync`），这一页的游标就是「过时的位置」，不能写回去。
    requestedCursor = cursor;
    try {
      page = await pullRows(requestedCursor, { timeoutSeconds, limit: PULL_LIMIT });
      break;
    } catch (err) {
      if (!(err instanceof SyncHttpError) || !err.isCursorReset) throw err;

      const decision = cursorResets.record();
      if (decision.action === 'giveup') {
        // 全量重拉之后游标仍然不被认：再拉下去就是死循环（实测能一秒打出几十个请求，
        // 最后把自己的账号打成 429）。停下来，把结论交给面板与「立即同步」。
        console.error(`同步游标连续 ${decision.attempt} 次失效，停止自动重试:`, err.message);
        throw new SyncCursorLoopError(decision.attempt);
      }

      console.warn(
        `同步游标失效（连续第 ${decision.attempt} 次），改从头重新拉取:`,
        err.message,
      );
      cursor = null;
      await saveCursor(null);
      // 服务端被回滚/换库时，本机那些「已同步」的行在服务端可能根本不存在。
      // 只重置游标会把它们永久留在本机，所以**首次**失效时顺带标脏，让下一轮 push 补回去；
      // 连续失效时不重复标脏——那会把整库反复推上去，是这场风暴的主要放大器。
      if (decision.markAllPending) await markAllPending();
      // 即使只失效一次也别立刻把下一轮请求打出去：给服务端与网络一点空隙
      await new Promise((resolve) => setTimeout(resolve, CURSOR_RESET_DELAY_MS));
      if (!isCurrent(gen)) return false;
      recoveredFromReset = true;
      // 下一轮循环无条件从头拉（cursor 已被置空）
      timeoutSeconds = 0;
    }
  }
  // 成功拿到一页：偶发超时计数清零。游标失效计数只在**普通**拉取成功后清零；
  // 410 恢复流程里的那次成功（recoveredFromReset）仍是同一段连续失效的一部分，
  // 在这里清零会让计数器永远停在 1，守卫形同虚设。
  pullTimeouts.reset();
  if (!recoveredFromReset) cursorResets.reset();
  if (!isCurrent(gen)) return false;

  const affected = await applyPage(page);
  /*
    拉取在飞期间可能发生过全量重同步（push 被判 `stale` / `conversation_deleted` →
    `forceFullResync` 把游标置空）。此时这一页的游标是重同步**之前**的位置，写回去就等于
    让全量重拉静静地不发生——而被拒的那几行正等着重拉才能回来。
  */
  if (cursor === requestedCursor) {
    cursor = page.cursor;
    await saveCursor(cursor);
  }
  setStatus({ lastSyncedAt: Date.now() });
  if (affected.length > 0) notifyApplied(affected);
  await refreshQueue();
  return page.has_more;
}

/**
 * 把一页服务端数据应用进本地库（**不触发**同步标记）。
 *
 * 删除是单向的：服务端说这个会话没了，本地就算还有内容也一起删——否则下次推送会把它
 * 复活成一条新会话。
 */
async function applyPage(page: PullResponse): Promise<string[]> {
  const affected: string[] = [];

  await runSyncInternal(async () => {
    // 本页里被删掉的会话：消息循环必须跳过它们，否则会把刚删掉的消息再 put 回来。
    // 今天服务端删墓碑时会级联删消息，所以同一页不会同时出现两者；但这层顺序依赖
    // 不该由「服务端实现细节」保证。
    const deletedIds = new Set(page.conversations.filter((row) => row.deleted).map((row) => row.id));

    for (const row of page.conversations) {
      const local = await db.sessions.get(row.id);
      if (row.deleted) {
        await db.messages.where('sessionId').equals(row.id).delete();
        if (local) await db.sessions.delete(row.id);
        affected.push(row.id);
        continue;
      }
      if (!shouldApplyRemote(row, local)) continue;
      await db.sessions.put(fromConversationRow(row, local));
      affected.push(row.id);
    }

    for (const row of page.messages) {
      if (deletedIds.has(row.conversation_id)) continue;
      const local = await db.messages.get(row.id);
      if (!shouldApplyRemote(row, local)) continue;
      await db.messages.put(fromMessageRow(row, local));
      affected.push(row.conversation_id);
    }
  });

  return [...new Set(affected)];
}

function notifyApplied(sessionIds: string[]): void {
  const unique = [...new Set(sessionIds.filter(Boolean))];
  for (const listener of [...appliedListeners]) listener(unique);
  // 其他标签页：让它们自己重读（BroadcastChannel 不回传给发送方）
  for (const id of unique) notifySessionsChanged(id);
}

// ---------------------------------------------------------------------
// 游标与回填
// ---------------------------------------------------------------------

async function loadCursor(id: string): Promise<string | null> {
  const record = await db.syncMeta.get(CURSOR_KEY);
  if (!record || record.userId !== id) return null;
  return record.value || null;
}

async function saveCursor(value: string | null): Promise<void> {
  if (!userId) return;
  await db.syncMeta.put({
    key: CURSOR_KEY,
    userId,
    value: value ?? '',
    updatedAt: Date.now(),
  });
}

/**
 * 丢弃游标，下一轮从 0 全量重拉。
 *
 * 只在 push 被判 `stale` / `conversation_deleted` 时用。这两种拒绝说明本地视图已经和
 * 服务端分叉，而**增量游标不再可信**：那条行的服务端 `version` 在本地编辑之前就已经被
 * 游标越过，`version > since` 再也不会把它发回来。`settleRow` 把这些行标成 synced 之后
 * 如果只是等下一轮 pull，本地被拒的内容会永久留在屏幕上，服务端版本永远回不来。
 *
 * 不复用 `markAllPending`：那是 410（服务端回滚/换库，本机全部行都可能不存在）的语义；
 * 这里服务端数据是好的，只需要重拉一次把它盖到本地。
 */
async function forceFullResync(): Promise<void> {
  cursor = null;
  await saveCursor(null);
  // pump 正在跑时它自己接下来的 pullOnce 就会用空游标；没在跑（如 `kickPush`）时
  // 由这里把 pump 拉起来，否则这条恢复路径会静静地不发生。
  requestPull();
}

/**
 * 首次同步：把本机已有内容全部标成待推送。
 *
 * 只做一次（用 `backfill` 标记）。换了账号要重做——游标和标记都是按 userId 校验的，
 * 登出时本地库本来也会被清空。
 */
/** 把本机所有行标成待推送（修订号不动：内容没变，只是「服务端可能没有」）。 */
async function markAllPending(): Promise<void> {
  await runSyncInternal(async () => {
    await db.sessions.toCollection().modify((session) => {
      session.syncState = 'pending';
      session.clientRev = session.clientRev ?? 0;
    });
    await db.messages.toCollection().modify((message) => {
      message.syncState = 'pending';
      message.clientRev = message.clientRev ?? 0;
    });
  });
}

async function backfillIfNeeded(id: string): Promise<void> {
  const done = await db.syncMeta.get(BACKFILL_KEY);
  if (done?.userId === id) return;

  await markAllPending();
  await db.syncMeta.put({ key: BACKFILL_KEY, userId: id, value: '1', updatedAt: Date.now() });
}

// ---------------------------------------------------------------------
// 给 UI / 登出流程用的查询
// ---------------------------------------------------------------------

/**
 * 尚未落到服务端的行数：`pending`（还会重试）+ `error`（服务端明确拒绝，需要用户处理）。
 *
 * error 必须一起算：它们同样只存在于本机，登出会一起清掉。只数 pending 会让确认框
 * 显示「0 条未同步」然后把拒收的内容删掉。
 */
export async function countUnsynced(): Promise<number> {
  const states = ['pending', 'error'] as const;
  let total = 0;
  for (const state of states) {
    total += await db.sessions.where('syncState').equals(state).count();
    total += await db.messages.where('syncState').equals(state).count();
  }
  return total;
}

export async function countPending(): Promise<number> {
  return countUnsynced();
}

/**
 * 从库里重算队列：`pending` 与 `rejected` 分开统计。
 *
 * 分开是 UI 的要求：两类行的含义完全不同——pending 会自己好，rejected 永远不会。
 * 合成一个数字后，角标会在被拒收后一直转圈，用户等多久都不会好。
 */
async function refreshQueue(): Promise<void> {
  try {
    const count = async (state: 'pending' | 'error'): Promise<number> =>
      (await db.sessions.where('syncState').equals(state).count()) +
      (await db.messages.where('syncState').equals(state).count());

    const [pending, rejected] = await Promise.all([count('pending'), count('error')]);
    const patch: Partial<SyncStatus> = {};
    if (pending !== status.pending) patch.pending = pending;
    if (rejected !== status.rejected) patch.rejected = rejected;

    // 原因从行上读，而不是只留在内存：刷新/重开页面后仍要能解释「为什么传不上去」。
    // 被拒的行被重试/删掉后原因自然消失，不会拿旧原因解释新状态。
    const rejectedReason =
      rejected === 0
        ? null
        : ((await db.messages.where('syncState').equals('error').first())?.syncError ??
          (await db.sessions.where('syncState').equals('error').first())?.syncError ??
          null);
    if (rejectedReason !== status.rejectedReason) patch.rejectedReason = rejectedReason;

    if (Object.keys(patch).length > 0) setStatus(patch);
  } catch (err) {
    console.warn('统计同步队列失败:', err);
  }
}

/** 立即重试一次（错误横幅与面板的行动入口）。不清 `lastError`：失败原因要留到真正成功。 */
export function retryNow(): void {
  if (!started) return;
  requestPush(0);
  requestPull();
}

/**
 * 把服务端拒收的行重新排进推送队列，返回重新入队的行数（不触发推送）。
 *
 * 抽出来是为了能在不启动同步引擎的情况下测：它只改本地标记，不碰网络。
 */
export async function requeueRejectedRows(): Promise<number> {
  let requeued = 0;
  await runSyncInternal(async () => {
    // 两张表分开写：`db.sessions` 与 `db.messages` 的 Table 类型不同，
    // 放进同一个循环会让 `modify` 的联合签名不可调用。
    requeued += await db.sessions.where('syncState').equals('error').count();
    await db.sessions
      .where('syncState')
      .equals('error')
      .modify({ syncState: 'pending', syncError: null });
    requeued += await db.messages.where('syncState').equals('error').count();
    await db.messages
      .where('syncState')
      .equals('error')
      .modify({ syncState: 'pending', syncError: null });
  });
  return requeued;
}

/**
 * 把服务端拒收的行重新排进推送队列，返回重新入队的行数。
 *
 * 拒收通常来自「单条过大」或「会话配额已满」——用户删掉旧内容、或服务端配额调整之后，
 * 同样的行就能推上去了。没有这个入口，那些行会永远停在 error，用户除了清空本机数据
 * 没有任何办法——而 UI 之前连它们存在都不说。
 */
export async function retryRejected(): Promise<number> {
  const requeued = await requeueRejectedRows();
  if (requeued > 0) {
    await refreshQueue();
    requestPush(0);
  }
  return requeued;
}

/**
 * 登出前最后一次推送，`timeoutMs` 到点就放弃（不阻塞用户退出）。
 *
 * 返回仍未能推送出去的行数：调用方据此决定要不要提醒用户「这些内容会丢」。
 */
export async function flushPending(timeoutMs = 2_000): Promise<number> {
  const deadline = Date.now() + timeoutMs;
  try {
    while (Date.now() < deadline) {
      const pushed = await pushBatch();
      if (pushed === 0) break;
    }
  } catch (err) {
    console.warn('登出前的最后一次同步失败:', err);
  }
  return countPending();
}
