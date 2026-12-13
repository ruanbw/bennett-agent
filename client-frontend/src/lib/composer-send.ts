/**
 * 发送按钮的可发送判定与提示文案。
 *
 * 抽成纯函数的理由：多个禁用理由的优先级会直接影响用户看到什么——上下文满了
 * 却提示「先移除附件」等于指错方向；空输入时按钮仍可点则像坏了。组件只负责读数。
 *
 * ## 附件只影响「能不能发」，不再直接禁用
 *
 * 附件本身是合法内容：一张图不配文字也能发。真正该拦的是「附件还在上传/上传失败」
 * ——那时点发送要么等，要么把失败的文件当成功发出去。数量上限也在这里挡一道，
 * 避免用户选了 10 个文件后才在服务端 422。
 *
 * ## 插队模式
 *
 * `queueInsert`（「生成中发送」= 插入排队）改变**生成期间**的发送语义：不再禁用，
 * 消息进队列等本轮结束。在 `resolveSendGate` 里它只影响提示文案；runtime 层的
 * `isSendDisabled` 由 `resolveComposerSendDisabled` 一并放行——不放行的话 composer
 * 的 `send` 在开头就返回，根本走不到 queue。空闲时的发送（以及上下文锁、附件失败、
 * 空输入三个硬闸门）与普通模式完全一致。
 *
 * ## 待审批为什么也是硬闸门
 *
 * 审批轮结束时本轮已经 finished，用户完全可以接着提下一个问题。但那张卡片是那批
 * 工具调用**唯一**的入口：服务端签发的回执（`approval.token`）只存在这条记录上，
 * 一旦被新问题顶走（或者被顺手 dismiss），这批调用就再也没有审批入口了。
 * 所以这里把它当硬闸门，并且用 tooltip 说清「先处理那张卡片」——禁用一个按钮却
 * 不说原因，用户只会以为界面坏了。
 */

/** 待审批时发送按钮的 tooltip，也是 `onNew` 抛给 composer 的文案。 */
export const PENDING_APPROVAL_TOOLTIP = '请先处理待审批的工具调用';

export interface SendGateInput {
  /** 本会话上下文已满（服务端已经会拒绝，这里只是不让人白点）。 */
  contextLocked: boolean;
  /** 输入框里已选的附件数（只算数量；内容上传在发送时进行）。 */
  attachmentCount: number;
  /** 已有附件上传失败：必须先移除，否则发出去的消息会少文件。 */
  attachmentError?: boolean;
  /** 单条消息的附件上限；缺省表示不检查。 */
  attachmentLimit?: number;
  /** 输入框没有文字（只有附件时仍可发送）。 */
  isEmpty: boolean;
  /** 仍有未处理的工具审批：先处理卡片，否则那批调用永久失去入口。 */
  pendingApproval?: boolean;
  /** 插队模式：生成期间的发送会进队列（只改文案，不加禁用）。 */
  queueInsert?: boolean;
  /** 本轮正在生成（配合 `queueInsert` 决定文案口径）。 */
  isRunning?: boolean;
}

export interface SendGate {
  disabled: boolean;
  /** 同时用作按钮的 tooltip 与 aria-label。 */
  tooltip: string;
}

export function resolveSendGate({
  contextLocked,
  attachmentCount,
  attachmentError = false,
  attachmentLimit,
  isEmpty,
  pendingApproval = false,
  queueInsert = false,
  isRunning = false,
}: SendGateInput): SendGate {
  // 先解释「为什么不能继续」，再解释临时性原因；附件可以移除，上下文锁不能。
  if (contextLocked) return { disabled: true, tooltip: '本会话上下文已满，请新建会话' };
  // 审批排在附件前面：附件可以自己移除，审批必须由用户做出决定
  if (pendingApproval) return { disabled: true, tooltip: PENDING_APPROVAL_TOOLTIP };
  if (attachmentError) return { disabled: true, tooltip: '有附件上传失败，请移除后重试' };
  if (attachmentLimit !== undefined && attachmentCount > attachmentLimit) {
    return { disabled: true, tooltip: `一条消息最多 ${attachmentLimit} 个附件，请先移除多余的` };
  }
  if (isEmpty && attachmentCount === 0) return { disabled: true, tooltip: '输入内容后发送' };
  if (queueInsert && isRunning) return { disabled: false, tooltip: '发送并排入队列，本轮结束后依次发出' };
  return { disabled: false, tooltip: '发送消息' };
}

/**
 * 「这条消息能不能发出去」的判定——`ChatProvider.onNew` 用它。
 *
 * 与按钮判定分开的理由：按钮管的是**能不能点**（禁用即可），这里管的是**点了之后**
 * 要不要抛 `MessageNotSentError`——抛了 composer 才会把草稿还给用户，不抛就是静默
 * 吞掉他刚打的那句话。抽成纯函数的理由与上面相同：组件在 node 环境测不了，而
 * 「什么情况下拦、拦的时候说什么」是最不能靠手点验证的一段。
 */
export interface NewMessageGateInput {
  /** 本会话已有生成在跑（`isRunActive`）。 */
  isRunning: boolean;
  /** 仍有未处理的工具审批（`pendingApproval` 非空）。 */
  hasPendingApproval: boolean;
  /** 插队模式：生成中的发送会进队列，不算被拦。 */
  queueInsert: boolean;
}

export interface NewMessageBlock {
  /** 抛给 composer 的 `MessageNotSentError` 文案（composer 据此恢复草稿）。 */
  message: string;
  /** 顶部内联提示（说明先做什么）；null 表示沿用既有反馈。 */
  notice: string | null;
}

/**
 * runtime 层 `isSendDisabled` 的判定——`ChatProvider` 装配 `useExternalStoreRuntime` 用。
 *
 * 这个开关比上面的按钮判定更靠前：assistant-ui 在 composer 的 `send` 开头直接
 * `return`，连 queue 都走不到。所以「生成中发送 = 插入排队」时**必须**在这里放行，
 * 否则按钮与 Enter 都会被 runtime 拦下，队列适配器挂得再对也没人调用。队列没挂
 *（block 档）时仍按旧行为锁住生成中的发送。
 *
 * 上下文锁与待审批不放行：前者服务端必然拒绝，后者一被新消息顶走，那批调用就永久
 * 失去审批入口（见 `resolveSendGate`）。它们与是否排队无关，插队模式也不该绕过。
 */
export interface ComposerSendDisabledInput {
  /** 本轮正在生成。 */
  isRunning: boolean;
  /** 插队模式：队列适配器已挂上，生成中的发送会进队列。 */
  queueInsert: boolean;
  /** 本会话上下文已满：硬闸门。 */
  contextLocked: boolean;
  /** 仍有未处理的工具审批：硬闸门。 */
  pendingApproval: boolean;
}

export function resolveComposerSendDisabled({
  isRunning,
  queueInsert,
  contextLocked,
  pendingApproval,
}: ComposerSendDisabledInput): boolean {
  return contextLocked || pendingApproval || (isRunning && !queueInsert);
}

export function resolveNewMessageBlock({
  isRunning,
  hasPendingApproval,
  queueInsert,
}: NewMessageGateInput): NewMessageBlock | null {
  // 审批优先：它存在时本轮一定已经结束（`isRunning` 为 false），两条判定不会同时
  // 成立，但顺序写死在这里，调用方不必知道它们的关系。
  //
  // 为什么是「拦住」而不是「顺手 dismiss」：dismiss 等于替用户做了一次「放弃执行」
  // 的安全决定，而且不可撤销（记录上不再有任何标记能恢复那批调用与回执）。卡片右上
  // 角的 × 已经是显式的放弃入口，让用户多花一次点击，远便宜于静默毁掉一次授权。
  if (hasPendingApproval) {
    return {
      message: PENDING_APPROVAL_TOOLTIP,
      notice:
        '这条消息没有发出去：上一轮还有工具调用等你批准。请先处理那张审批卡片（批准、拒绝，或点右上角的 × 放弃这一轮）。',
    };
  }
  if (isRunning && !queueInsert) return { message: '已有回复正在生成', notice: null };
  return null;
}
