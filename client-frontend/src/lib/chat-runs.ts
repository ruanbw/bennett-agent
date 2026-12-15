/**
 * 生成任务的编排门面（R-4 拆分之四）。
 *
 * 变化理由：编排策略——什么顺序、什么条件下做什么。此前这个文件同时承担传输、
 * 内存状态、持久化与会话列表通知，改任何一层都要动它。
 *
 * 现在职责分层：
 *   - 传输：`chat-transport`（fetch + SSE 分帧）
 *   - 状态：`chat-store`（run 状态机 + 订阅）
 *   - 存储：`chat-persistence`（Dexie 读写形状）
 *   - 编排：本文件
 *
 * 生成任务的生命周期因此仍然挂在模块上而不是 React 组件上：切换会话、组件卸载
 * 都不会中断请求，回到该会话时可以直接接着看流式输出。
 *
 * 跨标签页：生成路径由 `multi-tab` 的 run 锁互斥——同一会话同时只有一页在生成，另一页
 * 立即以错误收尾；run 收尾后广播失效通知，别的页据此重读会话列表与消息。
 * **已知限制**：跨标签同时手动改动同一批旧消息仍是后写覆盖（IndexedDB 不提供跨页事务
 * 协调），本轮只把生成路径互斥掉。
 */

import { db } from '../db';
import { HISTORY_LIMIT, PARTIAL_FLUSH_INTERVAL_MS } from './constants';
import {
  clearMessageApproval,
  clearMessageClarification,
  loadContextMessages,
  loadSessionMessages,
  saveFinal,
  saveProgress,
  touchSession,
} from './chat-persistence';
import {
  activeSessionIds,
  abortRun,
  applyEvent,
  appendNotice,
  clearApprovalForMessage,
  clearClarification,
  createRun,
  finishRun,
  getRun,
  isRunActive,
  markRunPersistFailed,
  setRunError,
  settleRunningToolCalls,
} from './chat-store';
import { ChatRequestError } from './chat-request-error';
import { cancelChatRun, fetchChatRunSnapshot, streamChat, streamRunEvents } from './chat-transport';
import { getSyncHead } from './sync/engine';
import { describeConnectionFailure } from './connection-failure';
import { notify } from './toast';
import { acquireRunLock, notifySessionsChanged as broadcastToOtherTabs } from './multi-tab';
import type { RunState } from './chat-store';
import type { ContextToolCall } from './chat-persistence';
import type { MessageRecord } from '../types';

// 对外保持单一入口：消费方只 import 本模块
export {
  getRun,
  isRunActive,
  isRunPersistFailed,
  getRunVersion,
  subscribeRun,
  getRunningSessionsKey,
  subscribeRunningSessions,
  removeRun as removeSessionRun,
  clearFinishedRun,
  abortRun as abortChatRun,
} from './chat-store';
export {
  buildLiveMessage,
  toRuntimeMessage,
  pendingApproval,
  pendingClarification,
  contextExhausted,
  type PendingApproval,
  type PendingClarification,
} from './chat-message';

// ---------------------------------------------------------------------
// 会话列表刷新通知
//
// 与 run 状态无关：标题、updatedAt 变化时 App 需要重载列表。这里只是一个
// 单槽回调，不引入订阅者集合。
// ---------------------------------------------------------------------
let sessionsChangedHandler: (() => void) | null = null;

/** App 注册：会话列表需要刷新时（标题/排序变化）回调。 */
export function setSessionsChangedHandler(handler: (() => void) | null): void {
  sessionsChangedHandler = handler;
}

export function notifySessionsChanged(): void {
  sessionsChangedHandler?.();
}

// ---------------------------------------------------------------------
// 编排
// ---------------------------------------------------------------------
/**
 * 立即把所有进行中 run 的当前内容落库，绕过 `PARTIAL_FLUSH_INTERVAL_MS` 节流。
 *
 * 页面隐藏/卸载时调用：那时定时器不一定还能跑，等下一次节流窗口等于丢掉最多
 * 800ms 的增量（用户看到的是「最后一句没写完」）。已完成（或不存在）的 run
 * 跳过——它们的终态由 saveFinal 负责。
 */
export function flushAllRunsNow(): void {
  for (const sessionId of activeSessionIds()) {
    const run = getRun(sessionId);
    if (!run || run.finished) continue;
    saveProgress(run.assistantMsgId, run).catch((err: unknown) =>
      console.warn('流式进度落库失败:', err),
    );
  }
}

/**
 * 中止所有在途生成（登出时用：旧账号的流不该在新账号登录前继续往库里写）。
 *
 * 不 await 各 run 的收尾，也不删 run 对象：
 *   - 收尾由 `executeRun` 的 finally 自己完成（落库 → finishRun），删掉 run 反而会
 *     让 UI 丢掉内存态；
 *   - 中止后那次终态落库是 `db.messages.update`，**行已被清空时是空操作**，
 *     所以只要调用方在其后清库（`clearAllLocalData`），就不会把旧账号的内容写回来。
 */
export function abortAllRuns(): void {
  for (const sessionId of activeSessionIds()) {
    abortRun(sessionId);
  }
}

/**
 * 用户点「停止」（含 Esc / assistant-ui 的 onCancel）的编排入口。
 *
 * 灰度开启且本轮已绑服务端 run（`serverRunId` 非空，响应头回填过）时，停止语义是
 * 「请求服务端取消」而不再是「断开连接就等于终止」：先等取消端点回快照（受理确认，
 * `cancel_requested=true`；在跑的单条工具调用不会被立即掐断，这是响应已声明的粒度），
 * 再 abort 本地控制器摘掉观看连接——顺序反过来，本地收尾会先把 run 标成已停止，
 * 而服务端 run 在灰度路径下根本不知道用户停过，还会在后台把整轮跑完。取消调不通
 * （网络/开关刚关）时照样 abort：本地「停下来不看」是底线，服务端意图以 DB 为准、
 * 调通的那一次才算数，失败只进日志。
 *
 * 收尾形态走既有终态渲染：本地 abort 让 `executeRun` 按 AbortError 收尾（stopped 落库），
 * 消息区按既有 `aborted` 分支出「已停止」状态行，不为取消另造一套终态 UI。开关关闭时
 * `serverRunId` 恒为 null，本函数退化成原 `abortRun` 纯断开语义，逐字不变。
 * 与 `abortChatRun` 的分工：会话删除、登出走纯 abort（登出按设计不取消服务端 run；
 * 删会话同理不在本函数语义内），只有「停止生成」这一个用户动作走这里。
 */
export async function stopChatRun(sessionId: string): Promise<void> {
  const run = getRun(sessionId);
  if (!run || run.finished) return;
  if (!run.serverRunId) {
    if (runIdSettled.has(run)) {
      // 响应头已经处理完（或首帧已到）且没有 run id：老路径没有可取消的服务端 run，
      // 保持纯断开语义。
      abortRun(sessionId);
    } else {
      // run id 还在路上（executeRun 可能还在 loadContextMessages / 等响应头）。
      // 此刻不能 abort：连接一断，X-Chat-Run-Id 就永远读不到，服务端后台 run 无人取消。
      // 先记下意图，等 onRunId 回来再补发取消。
      pendingServerCancels.add(run);
    }
    return;
  }
  await cancelRunAndAbort(run);
}

/**
 * 点停止时 run id 还没回来（响应头在途）的取消意图。onRunId 到达后消费一次：
 * 取消请求发完再把那一轮本地观看断掉。
 */
const pendingServerCancels = new WeakSet<RunState>();

/**
 * 已经确认不会再有 serverRunId 的 run：响应头处理完（有无 run id 都算），或者已经
 * 收到首个事件（没有新的响应头回调时，收到事件同样说明头早已处理过）。
 *
 * stopChatRun 靠它区分「run id 还在路上」与「老路径根本没有 run id」。
 */
const runIdSettled = new WeakSet<RunState>();

/** 取消一个已经知道 run id 的 run，随后断掉本地观看。 */
async function cancelRunAndAbort(run: RunState): Promise<void> {
  const runId = run.serverRunId;
  if (!runId) return;
  const snapshot = await cancelChatRun(runId);
  if (!snapshot) {
    console.warn('后台 run 取消请求未获确认，仍按本地停止收尾（服务端意图未落库）:', runId);
  }
  // 只断**当初被停止的那个 run**的控制器：取消请求最多等 5s，这段时间里旧 run 完全
  // 可能已结束、同一会话甚至起了下一轮。await 之后再按 sessionId 查表会 abort 新 run。
  run.controller.abort();
}

/**
 * 注册「离开页面 / 切到后台」时的补写钩子。返回解绑函数（测试与显式卸载用）。
 *
 * 必须在这里（模块级）注册而不是 React 组件里：run 的生命周期挂在模块上，切换
 * 会话、组件卸载都不会中断请求，钩子也不能跟着某个组件一起消失。
 * node 环境没有 window/document，直接短路——vitest 的 node environment 走这条路。
 */
export function registerLifecycleFlush(): () => void {
  if (typeof window === 'undefined' || typeof document === 'undefined') return () => {};

  const onPageHide = (): void => flushAllRunsNow();
  const onVisibilityChange = (): void => {
    if (document.visibilityState === 'hidden') flushAllRunsNow();
  };

  window.addEventListener('pagehide', onPageHide);
  document.addEventListener('visibilitychange', onVisibilityChange);

  return () => {
    window.removeEventListener('pagehide', onPageHide);
    document.removeEventListener('visibilitychange', onVisibilityChange);
  };
}

export interface StartChatRunParams {
  sessionId: string;
  assistantMsgId: string;
  model: string | null;
  reasoningEffort: string | null;
  /**
   * 本会话授予的权限键。调用方在起跑前从 `lib/permissions` 的会话存储读取，
   * 保证「用户刚在输入框勾选」立刻作用于这一轮，而不是等下一次渲染。
   */
  permissions?: string[] | null;
  /**
   * 审批续跑：`tool_call_id` → 是否批准。
   *
   * 带上它就改变了这次请求的形状：历史必须以一条带工具调用的助手消息结尾，
   * 并且把决定发回服务端。其余情况为 undefined。
   */
  approvals?: Record<string, boolean> | null;
  /** 拒绝理由（`tool_call_id` → 理由）：续跑时随被拒决定一并带上，只对拒绝条目生效。 */
  approvalReasons?: Record<string, string> | null;
  /** 审批回执：服务端签发的 HMAC，续跑时必须原样带回（见 `types.ApprovalState.token`）。 */
  approvalToken?: string | null;
  /**
   * 续跑要绑的服务端 run 标识（灰度路径）：上行 `run_id` 让服务端找到等待中的那一行。
   * 调用方没给时服务端回退到该用户唯一的在途行——那是兼容口径，不是主路；
   * 调用方给错时服务端回 404 而不是悄悄绑别的行。
   */
  serverRunId?: string | null;
  /**
   * 续跑时要回放的待审批调用（**从内存/库里取好的快照**）。
   *
   * 刻意由调用方显式传入，而不是让 `loadContextMessages` 从库里读 `approval`：
   * 那个字段必须在本轮起跑前清掉（否则下一轮会重复回放它），于是「清掉」与
   * 「读到」之间就有一场 IndexedDB 读写竞态——快一步读不到，慢一步又读到已经
   * 不该出现的数据。传快照让这件事变成确定性的。
   */
  resumeToolCalls?: ContextToolCall[] | null;
  /**
   * 起跑确认：run 真正起跑（跨标签锁没有被别的标签页占用）时调用一次。
   *
   * 审批续跑用它把「本次会话允许」的权限写入会话存储。写盘必须等这一刻：另一个
   * 标签页占着锁时本次 run 一个字都不发，提前写进去的授权会让下一轮同类调用静默
   * 跳过审批，而用户看到的是「审批未提交」。浏览器没有 Web Locks（`unsupported`）
   * 时运行照常开始，回调也必须调用，否则授权在这个浏览器上永远不会落盘。
   * 回调抛错只记日志，不影响本轮生成。
   */
  onStart?: () => void;
  /**
   * 起跑后先把这条助手消息的旧内容清空（审批续跑用：本轮要覆盖的是**已有记录**）。
   *
   * 为什么由 `executeRun` 清，而不是调用方在起跑前/后清：
   *
   *   - 清空必须排在本轮任何落库（`saveProgress` / `saveFinal`）之前，否则会擦掉刚
   *     流出的内容——这是「先清」的理由；
   *   - 但「这次起跑到底成不成」要等拿到 run 槽位（`createRun`）与跨标签锁
   *     （`acquireRunLock`）才知道，而清空不可逆——这是「先清」的代价：起跑失败或
   *     另一个标签页正在生成时，库里的正文与审批卡片已经没了，刷新后永久不可恢复。
   *
   * 交给 `executeRun` 就在同一个 await 链里：拿不到锁时一行都不动；拿到锁之后清理
   * 又天然排在所有写入之前。两件事同时成立，调用方不需要在两个错误之间选一个。
   */
  resetAssistantRecord?: boolean;
}

// ---------------------------------------------------------------------
// 跨标签失效后的消息重读
// ---------------------------------------------------------------------
/**
 * 请求把某个会话的消息列表从库里重读一次（跨标签失效通知调用）。
 *
 * 为什么绕成「造一个终态 run」：ChatProvider 里唯一一条「库里变了 → 重读整表」的通道是
 * 「本会话存在一个**已结束**的 run」（生成结束后的回读 + 丢弃内存态）。跨标签通知没有
 * 别的入口能触达它内部的 dbMessages，而本轮不动 ChatProvider，于是借这条既有通道发信号
 * ——这个 run 只活在内存里，绝不会走 saveFinal，库不会被它写坏。
 *
 * 覆盖层按库里那条记录逐字段摆好：回读要等一次 IndexedDB 往返，覆盖层若是空的，用户会
 * 看到已完成的回复先变空再变回来。
 *
 * 本页已有 run 内存态时直接跳过：本页自己的收尾会走同一条回读；而落库失败（persistFailed）
 * 的内存态是那份内容的唯一副本，更不能被顶掉。
 */
export async function requestSessionMessagesReload(sessionId: string): Promise<void> {
  if (getRun(sessionId)) return;

  let records: MessageRecord[];
  try {
    records = await loadSessionMessages(sessionId);
  } catch (err) {
    console.warn('跨标签重读会话消息失败:', err);
    return;
  }

  // 只覆盖助手消息：覆盖层按助手消息渲染，借用户消息的 id 会把提问画成回答
  const target = findLastAssistantRecord(records);
  if (!target) return;
  // 读库期间本页可能已经起了自己的 run（用户点了发送/重新生成），再确认一次
  if (getRun(sessionId)) return;

  const run = createRun({
    sessionId,
    assistantMsgId: target.id,
    model: null,
    reasoningEffort: null,
  });
  if (!run) return;

  run.content = target.content ?? '';
  run.thinking = target.thinking ?? '';
  run.thinkingMs = target.thinkingMs ?? 0;
  run.toolCalls = target.toolCalls ?? [];
  run.partOrder = target.partOrder ?? [];
  run.clarification = target.clarification ?? null;
  // 这些字段同样决定界面：漏掉 approval 会让审批卡闪断，漏掉 error 会让「重试」按钮消失。
  // 覆盖层要按库里那条记录完整还原，不能只填正文相关的几项。
  run.approval = target.approval ?? null;
  run.error = target.error ?? null;
  run.fallback = target.fallback ?? null;
  run.compaction = target.compaction ?? null;
  run.usage = target.usage ?? null;
  run.model = target.model ?? null;
  // 记录已经落库：它是否不完整按库里的取值，不能按「没收全」判成半截
  run.sawDone = true;

  const finished = finishRun(sessionId, { stopped: Boolean(target.stopped) });
  if (finished) finished.incomplete = Boolean(target.incomplete);
}

/**
 * 已试过自动续看的 run 标识：同一 run 在同一页面生命周期里只尝试一次。
 * loadMessages 会在多种场合回读整表（初次加载、生成结束回读、跨标签重读），
 * 没有这道闸每次回读都会对同一条未终态记录重复发快照请求并可能重复起跟随。
 */
const attemptedServerRunResumes = new Set<string>();

/**
 * 页面刷新/重进会话后的后台 run 恢复入口（设计 §7.2 的最小切片）：
 * 回读到一条 `incomplete` 且带 `serverRunId` 的助手消息时，先问服务端快照，本页没有
 * 活 run 内存态就造一个同 id 的内存 run 把记录播种进去，再按落库的 `lastSeq` 续看——
 * 已见区间不重放（服务端按游标回放、transport 按 seq 去重），新事件与实时流走同一条
 * `applyEvent` 路径，收尾与正常一轮完全一致（saveFinal + finishRun）。
 *
 * 能力边界（写明，不假装全覆盖）：
 * - 只对「本页那条记录就是发起设备写的」成立：记录上的游标与服务端 seq 是同一对配对快照。
 * - 另一台设备已在同一 run 上批过审批（服务端 segment_no 大于 1 且本页记录还带着旧审批卡）
 *   时直接放弃：那条记录的内容口径与新段不一致，拼接错误比不拼更糟，留给用户在审批卡上操作。
 * - 事件日志过期（410）或快照读不到（开关关了）：保持现行半截显示，不报错、不清记录。
 */
export async function resumePersistedServerRun(
  sessionId: string,
  records: readonly MessageRecord[],
): Promise<void> {
  if (getRun(sessionId)) return;
  const target = findLastAssistantRecord(records);
  const runId = target?.serverRunId;
  if (!target || !runId || target.incomplete !== true) return;
  if (attemptedServerRunResumes.has(runId)) return;
  attemptedServerRunResumes.add(runId);

  const snapshot = await fetchChatRunSnapshot(runId);
  if (!snapshot) return;
  if (target.approval && snapshot.segment_no > 1) return;
  if (getRun(sessionId)) return;

  const run = createRun({
    sessionId,
    assistantMsgId: target.id,
    model: target.model ?? null,
    reasoningEffort: null,
  });
  if (!run) return;

  // 播种与 requestSessionMessagesReload 同一套字段（漏 approval/error 界面会闪断），
  // 再把游标写回内存态：此后 saveProgress/saveFinal 都会带着同一对值续写。
  run.content = target.content ?? '';
  run.thinking = target.thinking ?? '';
  run.thinkingMs = target.thinkingMs ?? 0;
  run.toolCalls = target.toolCalls ?? [];
  run.partOrder = target.partOrder ?? [];
  run.clarification = target.clarification ?? null;
  run.approval = target.approval ?? null;
  run.error = target.error ?? null;
  run.fallback = target.fallback ?? null;
  run.compaction = target.compaction ?? null;
  run.usage = target.usage ?? null;
  run.model = target.model ?? null;
  run.serverRunId = runId;
  run.lastSeq = target.lastSeq ?? 0;

  // 与 executeRun 同一把跨标签锁：另一页已在跟随同一 run 时本页不重复消费事件
  // （服务端事件可重复读，但两页同时 applyEvent + 落库只会互相覆盖）。
  const lock = await acquireRunLock(sessionId);
  if (lock.kind === 'busy') {
    finishRun(sessionId, { stopped: true });
    return;
  }

  let lastFlushAt = 0;
  const flushPartial = (): void => {
    const now = Date.now();
    if (now - lastFlushAt < PARTIAL_FLUSH_INTERVAL_MS) return;
    lastFlushAt = now;
    saveProgress(run.assistantMsgId, run).catch((err: unknown) => console.warn('续看进度落库失败:', err));
  };

  let stopped = false;
  let streamFailed = false;
  try {
    for await (const event of streamRunEvents(runId, run.lastSeq ?? 0, {
      signal: run.controller.signal,
      onSeq: (seq) => {
        run.lastSeq = seq;
      },
    })) {
      if (applyEvent(sessionId, event)) flushPartial();
    }
  } catch (err) {
    if (err instanceof Error && err.name === 'AbortError') {
      stopped = true;
    } else {
      streamFailed = true;
      // 410（日志过期）等：已播种的内容留在内存与库里照常显示，错误只进日志——
      // 恢复失败不该比「半截显示」更糟（设计 §7.2 的过期口径）。
      console.warn('后台 run 续看失败，保持已落库内容:', err);
    }
  } finally {
    run.stopped = stopped;
    settleRunningToolCalls(run);
    // 快照已告诉我们这轮是 completed，但续看流一条事件都没有（游标正好在 last_seq：如
    // pagehide 补写发生在 done 之后、finishRun 之前的窗口）。此时记录上的 done 标记
    // 没落下来，不能因此把它重新判成 incomplete——快照已终态就按完整收尾。
    if (!streamFailed && snapshot.state === 'completed') run.sawDone = true;
    try {
      await saveFinal(run.assistantMsgId, run);
      await touchSession(sessionId);
    } catch (err) {
      if (markRunPersistFailed(sessionId)) {
        console.error('续看终态落库失败，已保留内存态:', err);
      }
    }
    broadcastToOtherTabs(sessionId);
    notifySessionsChanged();
    finishRun(sessionId, { stopped });
    if (lock.kind === 'held') lock.release();
  }
}

function findLastAssistantRecord(records: readonly MessageRecord[]): MessageRecord | null {
  for (let i = records.length - 1; i >= 0; i -= 1) {
    const record = records[i];
    if (record?.role === 'assistant') return record;
  }
  return null;
}

/**
 * 启动一次生成。同一会话同时只允许一个运行中的任务。
 *
 * 返回 run 对象（含 assistantMsgId 等），已在运行时返回 null。
 */
export function startChatRun(params: StartChatRunParams): RunState | null {
  const run = createRun(params);
  if (!run) return null;
  // 续跑绑定的 run 标识在起跑前就写进内存态：首个 saveProgress 落库时即与本轮内容配对。
  if (params.serverRunId) run.serverRunId = params.serverRunId;

  // 故意不 await：调用方（onNew / onReload）不需要等整段流结束
  void executeRun(
    run,
    params.approvals ?? null,
    params.resumeToolCalls ?? null,
    params.permissions ?? null,
    params.approvalToken ?? null,
    params.resetAssistantRecord === true,
    params.approvalReasons ?? null,
    params.onStart ?? null,
  );
  return run;
}

async function executeRun(
  run: RunState,
  approvals: Record<string, boolean> | null,
  resumeToolCalls: ContextToolCall[] | null,
  permissions: string[] | null,
  approvalToken: string | null,
  resetAssistantRecord: boolean,
  approvalReasons: Record<string, string> | null = null,
  onStart: (() => void) | null = null,
): Promise<void> {
  const { sessionId, assistantMsgId, model, reasoningEffort, controller } = run;

  // 跨标签互斥先于一切副作用：拿不到锁说明另一个标签页正在同一会话里生成，那条助手消息
  // 归它——本次 run 直接以终端错误收尾，既不发请求也不落库（写进去只会互相整段覆写）。
  const lock = await acquireRunLock(sessionId);
  if (lock.kind === 'busy') {
    // 审批续跑例外：它要覆盖的是一条**已有内容**的记录，库里的正文与审批卡片是本轮
    // 唯一的入口。把提示写进去等于把那条记录连同「用户还能再点一次」的出路一起抹掉
    // （刷新也回不来）。所以这条路径一个字都不落库，只发一条 toast 说明原因。
    // 随后的 finished-run 回读会按库里原样把审批卡片重新挂回来。
    if (resetAssistantRecord) {
      run.stopped = true;
      finishRun(sessionId, { stopped: true });
      notify('error', '另一个标签页正在生成回复，审批未提交：请等它完成后重新提交');
      return;
    }

    // 提示必须落库：只写内存的话，随后的 finished-run 回读会把它丢掉，用户只看到
    // 「消息发出去了、永远没有回复」。共享同一条助手记录（重生成竞态）时，持锁方
    // 会在自己的 saveFinal 里覆盖这里，最终内容仍以持锁方为准。
    appendNotice(sessionId, '另一个标签页正在生成回复，本次未发送', '请等待它完成后再重试。');
    run.stopped = true;
    try {
      await saveFinal(assistantMsgId, run);
    } catch (err) {
      console.warn('跨标签取消提示落库失败:', err);
    }
    finishRun(sessionId, { stopped: true });
    return;
  }

  // 起跑确认：跨标签锁没有被别的标签页占用时，审批续跑的「本次会话允许」才允许落盘——
  // 锁被占着时上面的 busy 分支已经 return，一个字都不写；没有 Web Locks（`unsupported`）
  // 时本轮照常发请求，授权也必须落盘。位置同样刻意：排在清空旧记录与任何请求之前，
  // 本轮一开跑授权就已生效。
  // 回调失败只记日志：权限没存下来顶多下一轮再问一次，不能因此中止本轮生成。
  if (onStart) {
    try {
      onStart();
    } catch (err) {
      console.warn('起跑确认回调失败（不影响本轮生成）:', err);
    }
  }

  // 审批续跑：清空上一轮的正文与待审批标记。
  //
  // 位置是刻意的：拿不到锁时（上面那条分支）一行都没动，所以起跑失败/被别的标签页
  // 抢走时库里的记录原样保留；拿到锁之后清理又排在本轮任何落库之前，不会擦掉刚流出
  // 的内容。`approval` 清掉是为了让卡片消失、下次 pull 也不会把它拉回来——本轮要用
  // 的调用快照与回执已经由调用方带在请求参数里，不依赖这条记录。
  // 清空之前先把原记录留一份：审批回执过期/跨设备 token 为空时服务端必然拒绝，
  // 而 `finally` 里的 saveFinal 会用「只剩错误提示」的 run 覆盖整行——原回答与审批卡
  // 一起永久消失。失败且本轮什么都没产出时把这份快照还原回去（错误仍保留，解释原因）。
  let preserved: PreservedAssistantRecord | null = null;
  if (resetAssistantRecord) {
    try {
      const existing = await db.messages.get(assistantMsgId);
      if (existing) {
        preserved = {
          content: existing.content,
          thinking: existing.thinking ?? '',
          thinkingMs: existing.thinkingMs ?? 0,
          toolCalls: existing.toolCalls ?? [],
          approval: existing.approval ?? null,
          clarification: existing.clarification ?? null,
          fallback: existing.fallback ?? null,
          partOrder: existing.partOrder,
          compaction: existing.compaction ?? null,
          usage: existing.usage ?? null,
        };
      }
    } catch (err) {
      // 读不到就退化成旧行为：至少本轮还能正常起跑。
      console.warn('审批续跑：读取旧记录失败，失败时无法还原:', err);
    }
    try {
      await db.messages.update(assistantMsgId, {
        content: '',
        thinking: '',
        thinkingMs: 0,
        toolCalls: [],
        stopped: false,
        clarification: null,
        approval: null,
        fallback: null,
        error: null,
      });
    } catch (err) {
      // 清不掉不影响本轮生成：内存覆盖层与终态落库都会盖过去
      console.warn('审批续跑：清空旧内容失败:', err);
    }
  }

  let lastFlushAt = 0;
  const flushPartial = (): void => {
    const now = Date.now();
    if (now - lastFlushAt < PARTIAL_FLUSH_INTERVAL_MS) return;
    lastFlushAt = now;
    // 落库失败不该中断生成
    saveProgress(assistantMsgId, run).catch((err: unknown) => console.warn('流式进度落库失败:', err));
  };

  let stopped = false;

  try {
    const resuming = approvals !== null && Object.keys(approvals).length > 0;
    const { messages: loaded, anchor: contextAnchor } = await loadContextMessages(sessionId, {
      excludeId: assistantMsgId,
      limit: HISTORY_LIMIT,
    });
    // 续跑：历史必须以「带工具调用的助手消息」结尾（服务端据此重建要续跑什么）。
    // 这条消息由调用方给的快照**构造**出来，不从库里读——理由见 `resumeToolCalls`。
    const contextMessages =
      resuming && resumeToolCalls && resumeToolCalls.length > 0
        ? [...loaded, { role: 'assistant', content: '', tool_calls: resumeToolCalls }]
        : loaded;

    for await (const event of streamChat({
      // 会话标识：服务端靠它把这一轮里发生的沙箱调用落到「本会话的那台机器」上
      sessionId,
      model,
      reasoningEffort,
      messages: contextMessages,
      // 上一轮上游回报的真实用量：有了它，服务端只估算它之后的那几条消息
      contextAnchor,
      // 同步水位透传：服务端灰度开关关时忽略、开时据此尝试副本重建；不读它选不选，
      // 回放逻辑一行不动（见 chat-transport 的 syncHead 说明）。
      syncHead: getSyncHead(),
      // 本轮授权集合：审批闸门据此跳过已授权的工具、拦下未授权的调用。
      permissions,
      approvals: resuming ? approvals : null,
      approvalReasons: resuming ? approvalReasons : null,
      approvalToken: resuming ? approvalToken : null,
      // 后台 run（灰度）：续跑时带上行内已知的 run_id 绑定同一行；响应头回来的新 id 与每帧 seq
      // 都写回内存态，随 saveProgress/saveFinal 一起落库（开关关闭时两者永不触发、保持初值）。
      runId: resuming ? run.serverRunId : null,
      onRunId: (id) => {
        run.serverRunId = id;
        // 停止早于响应头：run id 现在才到，补发取消（意图消费一次）。
        if (pendingServerCancels.delete(run)) void cancelRunAndAbort(run);
      },
      onRunIdSettled: () => {
        runIdSettled.add(run);
        // 响应头处理完仍没有 id（灰度开关关闭 / 老服务端）：老路径没有可取消的服务端
        // run，若用户已点停止，直接断本地观看。
        if (!run.serverRunId && pendingServerCancels.delete(run)) {
          run.controller.abort();
        }
      },
      onSeq: (seq) => {
        if (seq > (run.lastSeq ?? 0)) run.lastSeq = seq;
      },
      signal: controller.signal,
    })) {
      // 读到首帧时响应头早已处理过：此时还没有 serverRunId 就确认是老路径（没有 run
      // id 可等），停止键据此立刻走纯断开路径（也兜住未提供 onRunIdSettled 的调用）。
      if (!run.serverRunId) runIdSettled.add(run);
      if (applyEvent(sessionId, event)) flushPartial();
    }
  } catch (err) {
    if (err instanceof Error && err.name === 'AbortError') {
      // 用户停止 / 会话被删除：保留已收到的内容并标记为已停止
      stopped = true;
    } else {
      console.error('生成请求失败:', err);
      // 原始错误只进日志：Chrome 的「Failed to fetch」、Safari 的「Load failed」不是
      // 给用户看的文案。翻译后挂到 run.error 上，消息区才会出现「重试」按钮。
      const failure = describeConnectionFailure(err);
      // 429 带 `Retry-After` 时把「等到什么时候」一起带上：否则用户点「重试」只会
      // 立刻再吃一次 429，而按钮本身没有任何解释。
      const retryAfterAt =
        err instanceof ChatRequestError && err.retryAfterSeconds !== null
          ? Date.now() + err.retryAfterSeconds * 1000
          : null;
      setRunError(sessionId, {
        message: failure.message,
        retryable: failure.retryable,
        code: null,
        retryAfterAt,
      });
    }
  } finally {
    // saveFinal 会把 stopped 落库，先同步到 run 上，避免「内存已停止、库里仍是 false」
    run.stopped = stopped;

    // 终态落库前先结算仍在「进行中」的工具调用：saveFinal 写的是 run.toolCalls 原样，
    // 而把 running 改成 complete 的 finishRun 在它之后。不提前结算，库里会永久留着
    // 一条「进行中」，导出文件也跟着写错。
    settleRunningToolCalls(run);

    // 续跑失败且本轮没有产出任何内容：把清空前的正文与审批卡还原，错误仍保留。
    // 放在 settle 之后，避免把还原出来的 pending 调用改成 complete。
    // `sawError` 只在「出错前没有任何产出」时为 true；不能用 content 判——setRunError
    // 会把「请求失败：…」追加进 content，于是它永远非空。
    if (preserved && run.sawError && !run.thinking.trim() && run.toolCalls.length === 0) {
      Object.assign(run, preserved);
    }

    try {
      await saveFinal(assistantMsgId, run);
      await touchSession(sessionId);
    } catch (err) {
      // 落库失败时 DB 里的内容已不可信（可能是旧一轮的内容，甚至什么都没有）。
      // 标记后 finishRun 不会让 clearFinishedRun 丢掉内存态，UI 才能继续显示刚流出的回复。
      if (markRunPersistFailed(sessionId)) {
        console.error('消息落库失败，已保留内存态:', err);
      }
    }
    // 终态已落库（或已确认落不进去）：通知其他标签页重读。只广播 id，内容由它们自己去库
    broadcastToOtherTabs(sessionId);
    notifySessionsChanged();

    // 无论成功、失败还是中止，都必须在落库完成后再 finishRun，
    // 避免 ChatProvider loadMessages 读到未落盘状态并删掉 overlay 导致界面闪烁空白
    finishRun(sessionId, { stopped });

    // 持锁到 run 真正结束：放这里，中途 return、抛错都不会把锁漏在自己手里
    if (lock.kind === 'held') lock.release();
  }
}

/**
 * 用户忽略提问。
 *
 * 语义就是「记录上不再带 clarification」——`pendingClarification` 的推导条件因此
 * 不成立。改动前需要同时维护内存里的 `handled` 标记、一个 `resolvedClarificationIds`
 * 集合，以及刷新后的恢复循环，三者都在补偿「状态没有推导来源」。
 */
export function dismissClarification(sessionId: string, messageId: string): void {
  clearClarification(sessionId);
  if (!messageId) return;

  clearMessageClarification(messageId).catch((err: unknown) =>
    console.warn('清除待答提问失败:', err),
  );
}

// 模块加载即挂上「关页/切后台补写」：发生在任何组件挂载之前（也没有组件能保证
// 在页面隐藏时还活着）。
registerLifecycleFlush();

// ---------------------------------------------------------------------
// 审批续跑
// ---------------------------------------------------------------------
/**
 * 用户对一批待审批调用做出决定后，续跑那一轮。
 *
 * ## 为什么是「重跑同一条助手消息」而不是发一条新消息

    被拦下的那一轮**没有产生新的用户提问**（用户只是点了「批准」）。如果像普通消息那样
    先追加一条 user 消息，历史里就会多出一句用户根本没说过的话，模型会看到「他批准了
    什么？」这种不存在的追问。

    所以复用那条助手消息：清掉它的内容与待审批标记，把决定带进请求，让它重新生成为
    完整的回答。回放历史末尾那条带 `tool_calls` 的助手消息由 `executeRun` 用调用方给的
    快照**构造**（`resumeToolCalls`），不从库里读——服务端要靠它重建「要续跑什么」。

    ## 清库的位置：`executeRun` 里，拿到锁之后（`resetAssistantRecord`）

    这条 `update` 与本轮起跑后的 `saveProgress` / `saveFinal` 写的是**同一行**，所以
    清理必须排在它们之前——否则会擦掉刚流出的内容。但它同样**不能**排在「起跑成功」
    之前：清空不可逆，而槽位（`createRun`）与跨标签锁（`acquireRunLock`）都可能被抢。
    改动前就是先清后跑，于是被抢时库里的正文与审批卡片一起消失，刷新后永久不可恢复
    ——那一批被拦下的调用再没有审批入口。

    现在清空挂在 run 内部：拿不到锁时一行都不动，拿到锁之后才清，天然排在所有写入
    之前。两个方向的要求同时满足，调用方不必在两种损失之间取舍。

    清 `approval` 本身**不是**为了防止下一轮重复回放：`loadContextMessages` 用
    `excludeId: assistantMsgId` 把这条消息排除在历史之外，它上面残留什么都不会进请求。
    清它是为了让卡片消失、并让下次 pull 不再把它拉回来。

    ## 失败时

    槽位被占（本页已有 run）时 `isRunActive` 直接返回 false，一行都不动，卡片自己会
    提示「未能开始执行」；跨标签锁被抢时 `executeRun` 只发一条 toast、**不落库**，
    库里那条记录（正文 + 审批卡片 + 回执）原样保留，用户可以等对方跑完再点一次。
    落库失败只记日志：内存覆盖层与终态落库会盖过去。
 */
export async function resumeApprovalRun({
  sessionId,
  assistantMsgId,
  decisions,
  toolCalls,
  model,
  reasoningEffort,
  permissions,
  approvalToken,
  approvalReasons,
  serverRunId,
  onStart,
}: {
  sessionId: string;
  assistantMsgId: string;
  /** `tool_call_id` → 是否批准。必须覆盖该条消息上的**全部**待审批调用。 */
  decisions: Record<string, boolean>;
  /** 本次续跑要回放的待审批调用（调用方从消息 metadata 里取好的快照）。 */
  toolCalls: ContextToolCall[];
  model: string | null;
  reasoningEffort: string | null;
  /** 续跑时的授权集合；「本次会话允许」写入后要立刻带上，否则下一轮还会被拦。 */
  permissions?: string[] | null;
  /** 服务端签发的审批回执；缺了它服务端会拒绝续跑（失败关闭）。 */
  approvalToken?: string | null;
  /** 拒绝理由（`tool_call_id` → 理由）；只随被拒决定发，批准条目的理由不在这里。 */
  approvalReasons?: Record<string, string> | null;
  /** 本轮对应的服务端 run 标识（灰度路径，见 `StartChatRunParams.serverRunId`）。 */
  serverRunId?: string | null;
  /** 起跑确认（跨标签锁未被占用时调用一次）；用于把「本次会话允许」推迟到这一刻落盘。 */
  onStart?: () => void;
}): Promise<boolean> {
  if (Object.keys(decisions).length === 0) return false;
  // 槽位被占：一行都不动（清空不可逆，用户还能再点一次）。真正的清空已经挪到
  // `executeRun` 里，所以这里不再有任何写库动作。
  if (isRunActive(sessionId)) return false;

  return (
    startChatRun({
      sessionId,
      assistantMsgId,
      model,
      reasoningEffort,
      approvals: decisions,
      resumeToolCalls: toolCalls,
      permissions,
      approvalToken,
      approvalReasons,
      serverRunId,
      onStart,
      // 起跑成功（且拿到了跨标签锁）之后才清空旧内容与待审批标记
      resetAssistantRecord: true,
    }) !== null
  );
}

/** 审批续跑失败时要还原的字段：清空是不可逆的，而失败时用户还需要原回答与审批入口。 */
type PreservedAssistantRecord = Pick<
  RunState,
  | 'content'
  | 'thinking'
  | 'thinkingMs'
  | 'toolCalls'
  | 'approval'
  | 'clarification'
  | 'fallback'
  | 'partOrder'
  | 'compaction'
  | 'usage'
>;

/**
 * 用户不处理这批审批调用：清掉标记，本轮作废。
 *
 * 与「拒绝」的区别必须清楚：拒绝是一次**明确的决定**，会带着 `false` 续跑，模型因此
 * 知道该操作没被允许并能改走别的路；而 dismiss 是「用户不想现在决定」，续跑不会发生，
 * 那一轮就停在那里。把 dismiss 也当成拒绝去续跑，用户会看到一条自己没要求的新回答。
 *
 * 必须**同时**清内存与库，与 `dismissClarification` 完全对称：
 *   - 只清库：`ChatProvider` 的 `dbMessages` 是 useState 快照而非 live query，库里改了
 *     屏幕上的列表也不会变，卡片留在原处、再点也没用；
 *   - 只清内存：库里还带着 `approval`，刷新或下一次 pull 会把它重新拉回屏幕。
 *
 * 参数是**消息 id**（调用点手里只有它），所以内存态那边按消息 id 反查会话。
 */
export function dismissApproval(messageId: string): void {
  if (!messageId) return;
  clearApprovalForMessage(messageId);
  clearMessageApproval(messageId).catch((err: unknown) =>
    console.warn('清除待审批调用失败:', err),
  );
}
