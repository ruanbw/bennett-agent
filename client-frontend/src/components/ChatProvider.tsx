import {
  useCallback,
  useContext,
  useEffect,
  useMemo,
  useRef,
  useState,
  useSyncExternalStore,
} from 'react';
import type { PropsWithChildren, ReactNode } from 'react';
import {
  AssistantRuntimeProvider,
  createMessageQueue,
  MessageNotSentError,
  useExternalStoreRuntime,
} from '@assistant-ui/react';
import type { MessageQueueController } from '@assistant-ui/react';
import { XIcon } from 'lucide-react';
import { db, deleteMessages } from '../db';
import {
  buildLiveMessage,
  clearFinishedRun,
  dismissApproval,
  dismissClarification,
  getRun,
  getRunVersion,
  isRunActive,
  isRunPersistFailed,
  notifySessionsChanged,
  pendingApproval,
  pendingClarification,
  contextExhausted,
  resumeApprovalRun,
  resumePersistedServerRun,
  startChatRun,
  stopChatRun,
  subscribeRun,
  toRuntimeMessage,
} from '../lib/chat-runs';
import { apiFetch } from '../lib/api';
import { attachmentCountLimitMessage } from '../lib/attachment-labels';
import {
  ATTACHMENT_MAX_PER_MESSAGE,
  serverAttachmentAdapter,
  storedAttachmentsFromRuntime,
  toRuntimeAttachments,
} from '../lib/attachments';
import { buildApprovalResumeParams, resumeApprovalWithPermissions } from '../lib/approval-resume';
import { createPendingExchange, loadSessionMessages } from '../lib/chat-persistence';
import { resolveNewMessageBlock } from '../lib/composer-send';
import { FALLBACK_TITLE_CHARS, newMessageId } from '../lib/constants';
import { notify } from '../lib/toast';
import {
  FALLBACK_DEFAULT_PERMISSIONS,
  FALLBACK_PERMISSION_CATALOG,
  FALLBACK_PERMISSION_PRESETS,
  sessionPermissionStorage,
  readSessionPermissions,
} from '../lib/permissions';
import { useSandboxHeartbeat } from '../hooks/use-sandbox-heartbeat';
import { ApprovalProvider } from '../context/approval-context';
import { ClarificationProvider } from '../context/clarification-context';
import { ChatSessionContext, type ChatSessionContextValue } from '../context/chat-session';
import { useMessageQueuePref } from '../context/message-queue-pref-context';
import type {
  MessageAttachment,
  PermissionOption,
  PermissionPreset,
  RuntimeMessage,
} from '../types';

/** 模块级常量：runtime 对适配器对象做字段级比较，每次渲染新建会让它误以为适配器被换掉。 */
const ATTACHMENT_ADAPTERS = { attachments: serverAttachmentAdapter };

export interface ChatProviderProps {
  children: ReactNode;
  currentSessionId: string;
  currentModel: string | null;
  currentReasoningEffort: string;
  /** 服务端权限目录；缺省时使用内置兜底，保证能力接口没回来时选择器仍可用。 */
  permissionCatalog?: PermissionOption[];
  permissionPresets?: PermissionPreset[];
  defaultPermissions?: string[];
}

/**
 * `onNew` 只读取消息的内容部件。assistant-ui 的 `AppendMessage` 是 system/user/assistant
 * 三种形状的联合，`content` 成员类型随之退化成 `string | 部件数组` 的混合，无法直接收窄；
 * 这里按实际用到的契约声明局部结构类型，调用处结构赋值即可通过。
 */
interface AppendMessageInput {
  content: ReadonlyArray<{ type: string; text?: string }>;
  /** assistant-ui 已完成上传的附件；`send` 之后的附件才带服务端 id。 */
  attachments?: ReadonlyArray<{ id: string; name?: string; contentType?: string; type?: string }>;
}

/**
 * 队列派发进 `onNew` 的消息形状。
 *
 * `useExternalStoreRuntime` 的 `onNew` 实参是 assistant-ui 的 `AppendMessage`（比我们
 * 这里声明的字段多得多：parentId / runConfig / metadata…），但发送路径上真正被
 * `onNew` 读的只有 `content`——`ChatProvider.onNew` 只取 text 部件拼正文。按实际
 * 消费的契约声明，调用处结构与实现解耦。
 */
interface QueueDispatchMessage {
  content: ReadonlyArray<{ type: string; text?: string }>;
  attachments?: ReadonlyArray<{ id: string; name?: string; contentType?: string; type?: string }>;
}

// 会话上下文（sessionId / 一次性提示）定义在独立模块里：它同时被输入框草稿消费，
// 放在组件文件里会触发 react-refresh 的「只导出组件」规则。

/**
 * assistant-ui runtime 适配层：把「IndexedDB 里的已完成轮次」与「内存里的生成中轮次」
 * 合成一条消息列表，并把发送/重生成/中止接给 `lib/chat-runs`。
 *
 * 这里的几条不变量都是踩过坑之后立的规矩：
 *   - 只订阅当前会话的 run（O-1）——别的会话流式输出时这里不重渲染；
 *   - 待答提问是推导出来的（R-6），不维护可变标记；
 *   - 会话加载与 run 结束后的回读都带世代守卫：在途的旧快照不许覆盖乐观写入；
 *   - 发送路径上「乐观上屏 + startChatRun」之前不能压任何远端 await——标题生成是一次
 *     额外的模型调用，只能 fire-and-forget；
 *   - 会话级提示以组件形式导出（见 `ChatSessionNotices`）：ChatContainer 的 props 由
 *     App 提供，它拿不到当前会话 id。
 */
export function ChatProvider({
  children,
  currentSessionId,
  currentModel,
  currentReasoningEffort,
  permissionCatalog,
  permissionPresets,
  defaultPermissions,
}: ChatProviderProps) {
  // 服务端目录优先；接口失败/未返回时退回内置目录。数组引用来自 App 的 capabilities
  // 快照，保持稳定，回调依赖不会每帧失效。
  const permissionOptions =
    permissionCatalog && permissionCatalog.length > 0 ? permissionCatalog : FALLBACK_PERMISSION_CATALOG;
  const permissionPresetOptions =
    permissionPresets && permissionPresets.length > 0 ? permissionPresets : FALLBACK_PERMISSION_PRESETS;
  const permissionDefaults =
    defaultPermissions && defaultPermissions.length > 0 ? defaultPermissions : FALLBACK_DEFAULT_PERMISSIONS;
  const [dbMessages, setDbMessages] = useState<RuntimeMessage[]>([]);
  /**
   * 本会话的历史是否已读完。
   *
   * `false` 期间界面不把「消息为空」当成空对话——否则切会话的首帧会先闪一屏
   * 「今天有什么可以帮您？」，IndexedDB 读完才被整段替换。读失败也算读完：
   * 否则出错时永远停在占位。组件随会话 `key` 重挂，所以不需要手动重置。
   */
  const [messagesLoaded, setMessagesLoaded] = useState(false);
  const [notice, setNotice] = useState<string | null>(null);
  const messageSeqRef = useRef(0);
  /**
   * 回读世代号。
   *
   * 「会话加载」与「run 结束后回读」都是 await 回来整表覆盖 UI 列表；期间的任何乐观
   * 写入（新消息上屏、重新生成清空、失败回滚）都会让在途快照过期。开读前固定世代号，
   * 读回来只认最新一代，过期的直接丢弃。
   */
  const loadGenerationRef = useRef(0);

  // 只订阅当前会话：别的会话的增量不会让这里重渲染
  useSyncExternalStore(
    useCallback(
      (listener: () => void) => subscribeRun(currentSessionId, listener),
      [currentSessionId]
    ),
    useCallback(() => getRunVersion(currentSessionId), [currentSessionId])
  );

  // 「生成中发送」偏好：插入排队时才装配队列适配器；block 档 queue 为 undefined，
  // assistant-ui 按旧有行为禁用生成期间的发送。
  const queueMode = useMessageQueuePref().mode;
  const queueEnabled = queueMode === 'insert';

  const run = getRun(currentSessionId);
  const isRunning = Boolean(run && !run.finished);

  // ---------------------------------------------------------------------
  // 插入排队（「生成中发送」= 插入排队 时）
  // ---------------------------------------------------------------------
  // driver.run 里要调用的「发送核心」此时还没有定义（它在下面几百行处），所以经
  // dispatchCoreRef 间接引用。ref 的写入全部发生在 effect 里（见队列组装 effect）。
  const sendMessageCoreRef = useRef<(text: string, attachments: MessageAttachment[]) => Promise<void>>(
    async () => {}
  );

  // 队列控制器：useMemo 按开关创建（queueEnabled=false 时为 null——runtime 收到
  // undefined 的 queue 就按「无队列能力」处理，生成期间照旧锁发送）。驱动闭包引用
  // sendMessageCoreRef：ref 对象跨渲染恒定，派发时读到的 .current 永远是最近一次
  // effect 挂上的发送核心。
  const queueController = useMemo(() => {
    if (!queueEnabled) return null;
    return createMessageQueue({
      /**
       * 队列头部的消息离开队列：走与直接发送完全相同的「落库 → 乐观上屏 → 起跑」
       * 路径（发送核心），只是不带「已有回复正在生成」的抢占检查——驱动只在本轮
       * 结束后被调用，槽位理论上必然空闲。
       *
       * 发送核心是 async：失败时**必须**上报 notifyIdle。队列的推进位由 driver.run
       * 占住（占位到下一次 notifyIdle），而正常路径的 notifyIdle 来自 run 收尾的
       * isRunning 翻转——core 失败意味着根本不会有 run 收尾，不上报这条 idle 队列
       * 就永久卡住（后面的消息谁都放不出来）。失败的消息本身不还原回队列：发送核心
       * 内部已有完整的回滚与可见提示（与直接发送同一条路径），自动重发只会造成
       * 重复提问。
       */
      run: (message) => {
        const text = message.content
          .filter((c) => c.type === 'text')
          .map((c) => c.text)
          .join('\n');
        const attachments = storedAttachmentsFromRuntime(message.attachments);
        if (!text.trim() && attachments.length === 0) return;

        const queue = queueController;
        sendMessageCoreRef.current(text, attachments).catch((err: unknown) => {
          console.warn('队列消息派发失败:', err);
          // 本轮没有 run 收尾，手动交回推进位，放行下一条等待中的消息
          queue?.notifyIdle();
        });
      },
      // 不提供 cancel：「立即发送」不打断正在生成的回复——被打断的半截回复既浪费
      // 已产出的 token，也会让用户以为回答丢了。跳队只改变**下一条**是谁。
    });
    // 依赖只有开关：队列在「插队 ↔ 阻塞」切换时重建，清掉等待中的消息——切回
    // 阻塞档时用户显然不想让它们继续排队（列表也不可见了）。
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [queueEnabled]);

  // adapter 的引用必须稳定：useExternalStoreRuntime 对 adapter 做字段级比较，
  // 每次渲染新建对象会让 runtime 以为队列被换掉（重新挂 dispatch transform）。
  // enqueue/steer 包一层补齐 AppendMessage 的必填字段：composer.send 的直连路径
  // 由 assistant-ui 的 composerQueue 包装补齐过，这里兜住其余调用入口。
  const queueAdapter = useMemo(
    () =>
      queueController
        ? {
            ...queueController.adapter,
            enqueue: (message: QueueDispatchMessage) =>
              queueController.adapter.enqueue({
                ...message,
                parentId: null,
                sourceId: null,
                role: 'user',
                attachments: message.attachments ?? [],
                createdAt: new Date(),
                metadata: { custom: {} },
                runConfig: {},
              } as Parameters<MessageQueueController['adapter']['enqueue']>[0]),
            steer: (message: QueueDispatchMessage) =>
              queueController.adapter.steer({
                ...message,
                parentId: null,
                sourceId: null,
                role: 'user',
                attachments: message.attachments ?? [],
                createdAt: new Date(),
                metadata: { custom: {} },
                runConfig: {},
              } as Parameters<MessageQueueController['adapter']['steer']>[0]),
          }
        : null,
    [queueController]
  );

  // 用户点「停止」时暂停队列推进：被取消那一轮的收尾不该顺手把队头放出来——
  // 「停止」的语义是「别再生成」，不是「接着发下一条」。下一条消息在用户再次发送
  // （enqueue 解除暂停）时出现，与 assistant-ui 内建队列的取消语义一致。
  const onCancelRunRef = useRef<(() => void) | null>(null);
  useEffect(() => {
    onCancelRunRef.current = queueController && (() => queueController.notifyCancelled());
    return () => {
      onCancelRunRef.current = null;
    };
  }, [queueController]);

  // 会话切换（ChatProvider 按 sessionId 重挂载）即卸载：队列是会话私有的短期意图
  //（「本轮结束后发」），随组件一起消失。不静默丢弃——等待中的消息没发出去也没进
  // 历史，给一条可见提示；草稿不受影响（排队编辑时放回输入框的部分本来就没落草稿）。
  useEffect(() => {
    const queue = queueController;
    if (!queue) return undefined;
    return () => {
      const pending = queue.adapter.items.length + queue.adapter.steerItems.length;
      if (pending > 0) {
        queue.clear();
        notify('info', `已取消 ${pending} 条排队消息（已切换会话）`);
      }
    };
  }, [queueController]);

  // 会话一打开就给它名下的机器续命：服务端只按心跳与工具调用判定「这台机器还在被用」，
  // 没有心跳的机器 10 分钟后回收。放在 ChatProvider 而不是 ChatContainer：会话 id 只有
  // 这里有（ChatContainer 的 props 由 App 给）。
  useSandboxHeartbeat(currentSessionId);

  // 单调递增的时间戳：同一毫秒内连续写入也不会让消息错序
  const nextTimestamp = useCallback(() => {
    const now = Date.now();
    messageSeqRef.current = now <= messageSeqRef.current ? messageSeqRef.current + 1 : now;
    return messageSeqRef.current;
  }, []);

  const loadMessages = useCallback(async () => {
    const records = await loadSessionMessages(currentSessionId);
    // 后台 run 恢复入口（灰度路径）：回读到的未完成记录若带着服务端 run 游标，就按快照
    // 判断能否在本页续看（内部自带「同 run 只试一次」与跨标签锁）。开关关闭时记录上没有
    // 这些字段，函数直接返回；不 await——恢复是增强路径，不该挡住会话上屏。
    void resumePersistedServerRun(currentSessionId, records);
    // 取全表的 createdAt 最大值，而不是「排在最后那条」的：读取已按服务端 seq 排序，
    // 末条不一定是最晚创建的（两台设备时钟偏差时 seq 小的那条 createdAt 反而更大）。
    // 这里要的只是「本机新消息的时间戳必须大于库里任何一条」这个不变量——本地乐观
    // 写入的消息没有 seq、只按 createdAt 排，时间戳倒挂就会插到历史中间。
    for (const item of records) {
      if (item.createdAt > messageSeqRef.current) messageSeqRef.current = item.createdAt;
    }
    return records.map(toRuntimeMessage);
  }, [currentSessionId]);

  /** 乐观写入后调用：让所有在途回读作废，别再拿旧快照覆盖新状态。 */
  const invalidateInFlightLoad = useCallback(() => {
    loadGenerationRef.current += 1;
  }, []);

  /**
   * 数据库 → UI 的回读，带世代守卫；返回这次快照是否被采纳。
   *
   * `isActive` 是各 effect 的卸载标记：卸载后照旧忽略结果。
   */
  const applyDbSnapshot = useCallback(
    async (isActive: () => boolean): Promise<boolean> => {
      const generation = ++loadGenerationRef.current;
      const list = await loadMessages();
      if (!isActive() || generation !== loadGenerationRef.current) return false;
      setDbMessages(list);
      return true;
    },
    [loadMessages]
  );

  useEffect(() => {
    let active = true;
    applyDbSnapshot(() => active)
      .catch((err: unknown) => {
        console.warn('读取会话消息失败:', err);
      })
      // 成功、被更新一代取代、读失败都算「这一轮读完了」：占位必须能结束，
      // 否则一条 IndexedDB 异常就会让会话永远显示「加载中」。
      .finally(() => {
        if (active) setMessagesLoaded(true);
      });
    return () => {
      active = false;
    };
  }, [applyDbSnapshot]);

  // 数据库列表 + 正在生成的消息覆盖层
  let messages = dbMessages;
  if (run) {
    const live = buildLiveMessage(run);
    const index = dbMessages.findIndex((m) => m.id === run.assistantMsgId);
    messages =
      index < 0
        ? [...dbMessages, live]
        : dbMessages.map((m) => (m.id === run.assistantMsgId ? live : m));
  }

  // 待答提问：从消息列表推导，不看任何可变标记
  const activeClarification = pendingClarification(messages, isRunning);
  // 待审批调用同样是推导出来的（见 lib/chat-message.ts:pendingApproval）
  const activeApproval = pendingApproval(messages, isRunning);

  // 只取「有没有」而不把对象本身放进依赖：这两个推导每次渲染都返回新对象，
  // 拿它当依赖会让 effect 每帧重跑（回读 → setState → 再回读）。
  const hasPendingClarification = activeClarification !== null;
  const hasPendingApproval = activeApproval !== null;

  // 生成结束后：把最终内容从数据库读回来，再丢弃内存态
  // （若仍有待答提问或落库失败，clearFinishedRun 会保留内存态）
  const finishedRunId = run?.finished ? run.assistantMsgId : null;
  useEffect(() => {
    if (!finishedRunId) return undefined;
    let active = true;
    const settle = async () => {
      const applied = await applyDbSnapshot(() => active);
      // 快照被更新一代的写入取代时不丢内存态：库里可能是旧内容，界面反而会倒退
      if (applied) clearFinishedRun(currentSessionId);
    };
    settle().catch((err: unknown) => {
      console.warn('生成结束后回读会话消息失败:', err);
    });
    return () => {
      active = false;
    };
    // 待答/待审批从「有」变「无」时必须再跑一次：clearFinishedRun 在它们存在时
    // 会保留内存态（卡片要有依托），而用户点「忽略」只清字段，没有别的东西再叫它。
    // 这个已结束的 run 留着，`requestSessionMessagesReload` 就会永久跳过本会话——
    // 另一个标签页继续聊出来的消息，本页要切走再切回才看得到。
    // 重读一次库是必要的：`dbMessages` 是快照，忽略只改了 IndexedDB，不重读的话
    // 丢弃内存态后卡片会从旧快照里重新长出来。
  }, [finishedRunId, currentSessionId, applyDbSnapshot, hasPendingApproval, hasPendingClarification]);

  // 上下文锁：同样是推导出来的。服务端每轮都会拒绝（它才是闸门），这里只是不让
  // 用户白点一次发送，并给出去处——见 lib/chat-message.ts:contextExhausted。
  const contextLocked = contextExhausted(messages, currentModel);

  // 队列开始/结束推进。run 的生死就是 busy 边沿：起跑 notifyBusy（此后的发送进
  // 队列等待），收尾 notifyIdle（放行队头）。空闲时（没有 run）enqueue 会立即
  // 派发——所以「空闲时的发送」与旧路径等价，队列只是不再拦它。
  //
  // 模型在等用户输入（待答提问 / 待审批）时**不放行**：那个卡片需要用户先决定，
  // 下一轮的答案取决于这一轮怎么续。放行会让排队消息抢在回答前面，也把用户正在
  // 看的提问/审批卡顶走。等卡片处理完（推导状态消失），这个 effect 再跑一次 idle。
  // 上下文已满同理：放了也只会被服务端拒掉，消息反而从队列里消失。
  useEffect(() => {
    if (!queueController) return undefined;
    if (isRunning) {
      queueController.notifyBusy();
      return undefined;
    }
    if (activeClarification || activeApproval || contextLocked) return undefined;
    queueController.notifyIdle();
    return undefined;
  }, [isRunning, activeClarification, activeApproval, contextLocked, currentSessionId, queueController]);

  const dismissPendingClarification = useCallback(() => {
    if (!activeClarification) return;
    dismissClarification(currentSessionId, activeClarification.messageId);
  }, [activeClarification, currentSessionId]);

  /**
   * 提交审批决定：**重跑同一条助手消息**（不追加新的用户消息）。
   *
   * 用户点「批准」并没有提出新问题，追加一条 user 消息会在历史里造出一句他没说过的话，
   * 模型会以为存在这么一次追问。见 `lib/chat-runs.ts:resumeApprovalRun`。
   */
  const submitApproval = useCallback(
    async (
      decisions: Record<string, boolean>,
      grants: string[] = [],
      reasons?: Record<string, string>,
    ): Promise<boolean> => {
      if (!activeApproval || !currentSessionId) return false;
      const ok = await resumeApprovalWithPermissions({
        storage: sessionPermissionStorage(),
        sessionId: currentSessionId,
        grants,
        catalog: permissionOptions,
        presets: permissionPresetOptions,
        defaults: permissionDefaults,
        resume: (permissions) => {
          const plan = buildApprovalResumeParams(activeApproval, decisions, permissions, reasons);
          return resumeApprovalRun({
            sessionId: currentSessionId,
            assistantMsgId: activeApproval.messageId,
            decisions: plan.decisions,
            toolCalls: plan.toolCalls,
            model: currentModel,
            reasoningEffort: currentReasoningEffort,
            permissions: plan.permissions,
            // 服务端凭它确认这些 tool_call_id 确实是它发出去的；老状态里没有就是 null
            approvalToken: plan.approvalToken,
            // 拒绝理由：组装时已过滤为「被拒且非空」；不进回执签名，只进回灌文案
            approvalReasons: plan.approvalReasons,
          });
        },
      });
      if (ok) setNotice(null);
      return ok;
    },
    [
      activeApproval,
      currentSessionId,
      currentModel,
      currentReasoningEffort,
      permissionOptions,
      permissionPresetOptions,
      permissionDefaults,
    ]
  );

  /**
   * 用户放弃这批审批（卡片右上角的 ×）。
   *
   * 除了 `dismissApproval`（清内存 run + 清库），这里还要把**屏幕上那份快照**里这条
   * 消息的 approval 清掉：`dbMessages` 是 useState 快照而不是 live query，只改库的话
   * 卡片会留在原处。改动前只是「点了没反应」；现在 `onNew` 会因为「仍有未处理审批」
   * 拦住发送，卡片点不掉就等于把用户锁死在会话里（只能刷新）——而刷新后卡片正是从
   * 库里来、内存里没有 run，走的恰好是这条路径。
   */
  const dismissPendingApproval = useCallback(() => {
    if (!activeApproval) return;
    const messageId = activeApproval.messageId;
    dismissApproval(messageId);
    invalidateInFlightLoad();
    setDbMessages((prev) =>
      prev.map((m) =>
        m.id === messageId
          ? {
              ...m,
              metadata: {
                ...m.metadata,
                custom: { ...(m.metadata?.custom ?? {}), approval: null },
              },
            }
          : m
      )
    );
  }, [activeApproval, invalidateInFlightLoad]);

  const showNotice = useCallback((text: string) => setNotice(text), []);
  const dismissNotice = useCallback(() => setNotice(null), []);

  /**
   * 发送核心：把一段用户文本落库、乐观上屏并起跑。**不做**「已有回复正在生成」的
   * 抢占检查（那属于发送门，见 `onNew`），调用方各按自己的时机判定。
   *
   * 单独抽出来的原因：队列派发（`driver.run`）与直接发送（`onNew`）要走**完全相同**
   * 的路径——同一个事务写两条记录、同一次乐观上屏、同一个标题生成入口。复制一份
   * 迟早漂移（比如有人只在其中一条路径上修回滚）。
   */
  const sendUserTextCore = useCallback(
    async (sessionId: string, userText: string, attachments: MessageAttachment[] = []): Promise<void> => {
      const userMsgId = newMessageId();
      const assistantMsgId = newMessageId();
      const userCreatedAt = nextTimestamp();
      const assistantCreatedAt = nextTimestamp();

      /** 库里的两条记录与已乐观上屏的用户消息一起清掉，并给出可见提示。 */
      const rollback = async (reason: string): Promise<void> => {
        try {
          await deleteMessages([userMsgId, assistantMsgId]);
        } catch (err) {
          console.error('回滚未发送的消息失败:', err);
        }
        invalidateInFlightLoad();
        setDbMessages((prev) => prev.filter((m) => m.id !== userMsgId));
        showNotice(reason);
      };

      try {
        // 首轮判定与写入在同一个事务里：不留「数完还没写」的窗口，也不多一次往返
        const priorCount = await createPendingExchange({
          sessionId,
          userMsgId,
          assistantMsgId,
          userText,
          attachments,
          userCreatedAt,
          assistantCreatedAt,
        });

        invalidateInFlightLoad();
        setDbMessages((prev) => [
          ...prev,
          {
            id: userMsgId,
            role: 'user',
            // 只发附件时没有文本部件：强行塞一条空 text 会在界面上留下一个空行。
            content: userText.trim() ? [{ type: 'text', text: userText }] : [],
            ...(attachments.length > 0 ? { attachments: toRuntimeAttachments(attachments) } : {}),
            createdAt: new Date(userCreatedAt),
          },
        ]);

        const startedRun = startChatRun({
          sessionId,
          assistantMsgId,
          model: currentModel,
          reasoningEffort: currentReasoningEffort,
          // 发送时现读：用户可能刚在输入框改完权限，不依赖任何异步 state 的同步时机。
          permissions: readSessionPermissions(
            sessionPermissionStorage(),
            sessionId,
            permissionOptions,
            permissionPresetOptions,
            permissionDefaults,
          ).permissions,
        });
        if (!startedRun) {
          // 并发发送抢走了 run 槽位：必须回滚，否则库里与界面上都会留下一条永远没有
          // 回复的空白助手消息
          await rollback('消息未发送成功：已有回复正在生成，请稍后重试');
          throw new MessageNotSentError('已有回复正在生成');
        }

        setNotice(null);
        // 用户在提问未答时直接发了新消息，等于放弃那轮提问。清得**晚一点**：
        // 写入/起跑失败会回滚消息，而提问一旦清掉就再也回不来（它由最后一条助手消息
        // 的 metadata 推导），用户会既看不到问题、也不知道自己被问了什么。
        dismissPendingClarification();

        if (priorCount === 0) {
          // 标题只是装饰：与消息显示、生成完全解耦，失败也不该打扰用户。
          // 只发附件时没有正文，用附件名当标题素材——空串会让会话在列表里没有名字。
          const titleSeed = userText.trim() || attachments.map((attachment) => attachment.name).join('、');
          void nameSessionFromFirstMessage(sessionId, titleSeed, currentModel).catch(
            (err: unknown) => console.warn('自动生成会话标题失败:', err)
          );
        }
      } catch (err) {
        if (err instanceof MessageNotSentError) throw err;
        console.error('发送消息失败:', err);
        await rollback('消息未发送成功，请重试');
        // 抛给 composer：它会恢复发送时清空的草稿，用户不用重打
        throw new MessageNotSentError('消息未发送成功，请重试');
      }
    },
    [
      currentModel,
      currentReasoningEffort,
      nextTimestamp,
      dismissPendingClarification,
      invalidateInFlightLoad,
      showNotice,
      permissionOptions,
      permissionPresetOptions,
      permissionDefaults,
    ]
  );

  // 队列驱动引用的发送核心：ref 保证 createMessageQueue 只建一次的前提下，
  // 派发时拿到最新的回调（模型/权限等变了也能反映在下一次派发上）。effect 里
  // 同步赋值：effect 在 commit 后立即跑，早于任何一次用户交互触发的派发。
  useEffect(() => {
    sendMessageCoreRef.current = (text, attachments) => {
      if (!currentSessionId) return Promise.resolve();
      return sendUserTextCore(currentSessionId, text, attachments);
    };
    return () => {
      sendMessageCoreRef.current = async () => {};
    };
  }, [currentSessionId, sendUserTextCore]);

  /**
   * 发送新消息。
   *
   * 顺序是刻意的：落库 → 乐观上屏 → 启动 run，这三步都不等任何远端请求；标题生成放到
   * 最后且不 await。此前标题请求压在中间，首条消息既不显示也没有「生成中」，首 token
   * 还要多等一整次标题调用的时间；更糟的是那段 await 期间 `isRunActive` 仍是 false，
   * 第二个发送者会抢走 run 槽位，让第一条消息留下永远没有回复的空白气泡。
   */
  const onNew = useCallback(
    async (message: AppendMessageInput) => {
      if (!currentSessionId) return;
      // 发送门：已有生成在跑 / 仍有未处理的工具审批。抛给 composer 恢复草稿，而不是
      // 静默丢掉用户刚输入的内容；审批那条还会留一条内联提示，说清先处理什么。
      //
      // 为什么审批必须在这里拦：审批轮结束时本轮已经 finished，用户完全可以接着提
      // 下一个问题。但那张卡片是那批工具调用唯一的入口（回执也存在那条记录上），
      // 新问题一发，那批调用就再也没有审批入口了。详细取舍见
      // `lib/composer-send.ts:resolveNewMessageBlock`。
      const block = resolveNewMessageBlock({
        isRunning: isRunActive(currentSessionId),
        hasPendingApproval,
        queueInsert: queueEnabled,
      });
      if (block) {
        if (block.notice) showNotice(block.notice);
        throw new MessageNotSentError(block.message);
      }

      const userText = message.content
        .filter((c) => c.type === 'text')
        .map((c) => c.text)
        .join('\n');
      const attachments = storedAttachmentsFromRuntime(message.attachments);

      if (attachments.length > ATTACHMENT_MAX_PER_MESSAGE) {
        notify('error', attachmentCountLimitMessage(ATTACHMENT_MAX_PER_MESSAGE));
        throw new MessageNotSentError('附件数量超出上限');
      }

      if (!userText.trim() && attachments.length === 0) return;

      // 起跑前最后一次确认：队列模式下空闲发送与队列派发共用这条路径，槽位若在
      // await 落库期间被抢走，靠 startChatRun 的返回值判定并回滚。
      if (queueEnabled && isRunActive(currentSessionId))
        throw new MessageNotSentError('已有回复正在生成');

      await sendUserTextCore(currentSessionId, userText, attachments);
    },
    [currentSessionId, queueEnabled, hasPendingApproval, showNotice, sendUserTextCore]
  );

  /**
   * 重新生成 (Reload)。
   *
   * assistant-ui 传进来的 `parentId` 是**被重新生成那条消息的前一条消息 id**。此前这里
   * 忽略参数、固定取最后一条：在历史回答上点重新生成会静默重跑最后一条——覆盖它的内容，
   * 还再花一次额度。只有定位不到时才退回最后一条助手回答，并在 console 留下说明。
   */
  const onReload = useCallback(
    async (parentId: string | null) => {
      if (!currentSessionId || isRunActive(currentSessionId) || messages.length === 0) return;
      // 待审批时「重新生成」会起一轮不带 approvals 的新请求，finally 的 saveFinal 把
      // 这一行的 approval 写成 null：被拦下的调用既没执行，也再没有审批入口。
      // 与发送门同一道硬闸门，先处理审批再重生成。
      if (hasPendingApproval) {
        showNotice('请先处理待审批的工具调用，再重新生成');
        return;
      }

      // 重新生成时，本轮提问自然作废
      dismissPendingClarification();

      const target = resolveReloadTarget(messages, parentId);
      if (!target) return;
      if (target.fellBack) {
        console.warn('重新生成：未能按 parentId 定位目标消息，退回最后一条助手回答', parentId);
      }
      if (!target.message.id) return;
      const targetId = target.message.id;

      const startedRun = startChatRun({
        sessionId: currentSessionId,
        assistantMsgId: targetId,
        model: currentModel,
        reasoningEffort: currentReasoningEffort,
        permissions: readSessionPermissions(
          sessionPermissionStorage(),
          currentSessionId,
          permissionOptions,
          permissionPresetOptions,
          permissionDefaults,
        ).permissions,
      });
      if (!startedRun) {
        // run 槽位被别处抢占：先别清内容，否则这条回答会白丢
        showNotice('重新生成失败：已有回复正在生成，请稍后重试');
        return;
      }
      setNotice(null);

      try {
        await db.messages.update(targetId, {
          content: '',
          thinking: '',
          thinkingMs: 0,
          toolCalls: [],
          stopped: false,
          clarification: null,
          // 重新生成是全新一轮：旧的失败/备用模型事实不能带进来
          fallback: null,
          error: null,
        });
      } catch (err) {
        // 清不掉旧内容不影响本轮生成：内存覆盖层与终态落库都会盖过去
        console.warn('重新生成：清空旧内容失败:', err);
      }

      invalidateInFlightLoad();
      setDbMessages((prev) =>
        prev.map((m) =>
          m.id === targetId
            ? {
                ...m,
                content: [],
                metadata: {
                  custom: { stopped: false, thinkingMs: 0, clarification: null, fallback: null, error: null },
                },
              }
            : m
        )
      );
    },
    [
      currentSessionId,
      currentModel,
      currentReasoningEffort,
      messages,
      dismissPendingClarification,
      invalidateInFlightLoad,
      showNotice,
      permissionOptions,
      permissionPresetOptions,
      permissionDefaults,
      hasPendingApproval,
    ]
  );

  // adapter 声明 onCancel 返回 Promise<void>；停止编排是异步的（灰度路径先向服务端请求取消
  // 再断本地观看，见 chat-runs.stopChatRun），这里 await 它保证顺序。
  const onCancel = useCallback(async () => {
    if (currentSessionId) {
      // 先暂停队列推进再中止：中止那一轮的收尾（finishRun → notifyIdle）不应把队头
      // 放出来，否则「停止生成」会变成「跳到下一条排队消息」。
      onCancelRunRef.current?.();
      await stopChatRun(currentSessionId);
    }
  }, [currentSessionId]);

  /**
   * 用户在输入框上方选定/输入后提交：把答案作为新一轮用户消息发给模型。
   *
   * **不在这里清提问**：清理放在 `onNew` 起跑成功之后。写入/抢槽失败会回滚消息，而提问
   * 若已被清掉就再也回不来（它由最后一条助手消息的 metadata 推导），用户会既看不到
   * 问题、也不知道自己被问了什么。Promise 原样交回弹层，失败时那里能解锁并提示重试。
   */
  const submitClarificationAnswer = useCallback(
    async (answerText: string): Promise<void> => {
      try {
        await onNew({ content: [{ type: 'text', text: answerText }] });
      } catch (err) {
        // 失败提示已由 onNew 的 rollback 给出（「消息未发送成功…」），这里只留日志
        console.warn('提交澄清回答失败:', err);
        throw err;
      }
    },
    [onNew]
  );

  const runtime = useExternalStoreRuntime({
    messages,
    isRunning,
    // 上下文已满时连发送按钮一起禁掉：同一模型下重发必然同样失败，历史只会更长。
    // 待审批同理（硬闸门，见 `lib/composer-send.ts`）：放行等于让那批被拦下的调用
    // 永久失去审批入口。runtime 层再挡一道，队列派发（`driver.run`）也走不到发送。
    isSendDisabled: isRunning || contextLocked || hasPendingApproval,
    // 附件适配器：声明后 composer 的附件入口/拖拽/粘贴能力随之打开（capabilities.attachments）。
    // 上传发生在点发送时（`send`），失败会把附件退回输入框并显示原因。
    adapters: ATTACHMENT_ADAPTERS,
    onNew,
    onReload,
    onCancel,
    // 插入排队时把适配器交给 runtime：capabilities.queue 随之打开——生成期间发送
    // 按钮可用、Enter 直接入队；派发（driver.run）由上面的 busy/idle 边沿驱动。
    queue: queueAdapter ?? undefined,
    convertMessage,
  });

  const sessionContext = useMemo<ChatSessionContextValue>(
    () => ({ sessionId: currentSessionId, notice, dismissNotice, messagesLoaded }),
    [currentSessionId, notice, dismissNotice, messagesLoaded]
  );

  return (
    <ChatSessionContext.Provider value={sessionContext}>
      <AssistantRuntimeProvider runtime={runtime}>
        <ClarificationProvider
          value={{
            pending: activeClarification,
            answer: submitClarificationAnswer,
            dismiss: dismissPendingClarification,
          }}
        >
          <ApprovalProvider
            value={{
              pending: activeApproval,
              submit: submitApproval,
              dismiss: dismissPendingApproval,
            }}
          >
            {children}
          </ApprovalProvider>
        </ClarificationProvider>
      </AssistantRuntimeProvider>
    </ChatSessionContext.Provider>
  );
}

/** 提取到组件外部的稳定转换器，避免重渲染破坏 @assistant-ui 的转换器内部缓存。 */
function convertMessage(m: RuntimeMessage) {
  return {
    id: m.id,
    role: m.role,
    content: m.content,
    createdAt: m.createdAt,
    status: m.status,
    metadata: m.metadata,
    // 转换器是白名单式的：漏掉这一项，运行时拿到的消息就没有缩略图（历史与乐观消息都是）。
    ...(m.attachments ? { attachments: m.attachments } : {}),
  };
}

/** 重新生成的落点：`fellBack` 表示没能按 parentId 定位，退回了最后一条助手回答。 */
interface ReloadTarget {
  message: RuntimeMessage;
  fellBack: boolean;
}

/**
 * 由 assistant-ui 传来的 `parentId` 定位要重新生成的那条助手消息。
 *
 * `parentId` 是被重生成消息的**前一条**消息 id，所以落点是它后面那条；定位不到时（空、
 * 已删除、后继不是助手消息）退回最后一条助手回答，由调用方记录日志。
 */
function resolveReloadTarget(
  messages: readonly RuntimeMessage[],
  parentId: string | null
): ReloadTarget | null {
  if (parentId) {
    const parentIndex = messages.findIndex((m) => m.id === parentId);
    const following = parentIndex >= 0 ? messages[parentIndex + 1] : undefined;
    if (following?.role === 'assistant') return { message: following, fellBack: false };
  }

  for (let i = messages.length - 1; i >= 0; i -= 1) {
    const candidate = messages[i];
    if (candidate?.role === 'assistant') return { message: candidate, fellBack: true };
  }
  return null;
}

/**
 * 会话级提示条：发送未成功 / 本轮回复未能落库。
 *
 * 消费端做成组件而不是让 ChatContainer 自己查：ChatContainer 的 props 由 App 给出，
 * 拿不到当前会话 id，而「本轮是否落库失败」只有 run store 知道（按 sessionId 查询）。
 * ChatContainer 只需在顶部渲染 `<ChatSessionNotices />`。
 */
export function ChatSessionNotices() {
  const session = useContext(ChatSessionContext);
  if (!session) return null;
  return <SessionNotices {...session} />;
}

const SessionNotices = ({ sessionId, notice, dismissNotice }: ChatSessionContextValue) => {
  // 落库失败时 run 的内存态会被保留（clearFinishedRun 不删），这里订阅同一份状态，
  // 提示条因此跟着 run 的生死出现/消失，不需要额外的跨组件通道
  const persistFailed = useSyncExternalStore(
    useCallback((listener: () => void) => subscribeRun(sessionId, listener), [sessionId]),
    useCallback(() => isRunPersistFailed(sessionId), [sessionId])
  );

  const [banner, setBanner] = useState({ failed: persistFailed, dismissed: false });
  if (banner.failed !== persistFailed) {
    // 落库失败标志重新置位（下一轮又失败）时允许提示条再次出现——
    // 否则用户关过一次就再也看不到数据丢失警告
    setBanner({ failed: persistFailed, dismissed: false });
  }

  const showPersistBanner = persistFailed && !banner.dismissed;
  if (!notice && !showPersistBanner) return null;

  return (
    <div className="flex flex-col gap-2 px-3 pt-3">
      {notice && <NoticeBanner onDismiss={dismissNotice}>{notice}</NoticeBanner>}
      {showPersistBanner && (
        <NoticeBanner onDismiss={() => setBanner({ failed: persistFailed, dismissed: true })}>
          本轮回复未能保存到本地，刷新后可能丢失
        </NoticeBanner>
      )}
    </div>
  );
};

/** 可关闭的提示条。role="alert"：错误提示必须被读屏读出来，不能只靠视觉。 */
const NoticeBanner = ({ children, onDismiss }: PropsWithChildren<{ onDismiss: () => void }>) => (
  <div
    role="alert"
    className="flex items-start justify-between gap-3 rounded-md border border-destructive/40 bg-destructive/10 px-3 py-2 text-xs text-destructive"
  >
    <span className="leading-relaxed">{children}</span>
    <button
      type="button"
      onClick={onDismiss}
      aria-label="关闭提示"
      className="shrink-0 cursor-pointer rounded p-0.5 transition hover:bg-destructive/10 focus-visible:ring-2 focus-visible:ring-ring focus-visible:outline-none"
    >
      <XIcon className="size-3.5" aria-hidden="true" />
    </button>
  </div>
);

/**
 * 首轮对话后自动命名会话。
 *
 * 先用首条消息占位（立即反馈），再后台请模型提炼精简标题。模型调用失败就保留占位标题
 * ——标题只是装饰，不该让用户看到报错。
 *
 * 调用方必须 fire-and-forget：这是一次额外的模型调用 + 限流等待，任何 await 到它都会
 * 拖慢首条消息的显示与生成。
 */
async function nameSessionFromFirstMessage(
  sessionId: string,
  userText: string,
  model: string | null
) {
  const placeholder =
    userText.slice(0, FALLBACK_TITLE_CHARS) +
    (userText.length > FALLBACK_TITLE_CHARS ? '...' : '');
  await db.sessions.update(sessionId, { title: placeholder, updatedAt: Date.now() });
  notifySessionsChanged();

  try {
    const res = await apiFetch('/api/chat/title', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ model, prompt: userText }),
    });
    if (!res.ok) return;

    const data = await res.json();
    if (!data?.title) return;

    await db.sessions.update(sessionId, { title: data.title, updatedAt: Date.now() });
    notifySessionsChanged();
  } catch (err) {
    console.warn('自动生成会话标题失败，保留占位标题:', err);
  }
}
