/**
 * 审批续跑的编排（从 `ChatProvider` 抽出来的可测部分）。
 *
 * 两块东西必须在同一条路径上：
 *   1. 卡片上的待审批状态 → 续跑请求参数（决定、回放的调用快照、回执 token、授权集合）；
 *   2. 「本次会话允许」先写会话权限、起跑失败再写回旧值。
 *
 * 它们原本写在组件的 `useCallback` 里，而组件测试在 node 环境下跑不了（仓库没有
 * jsdom，`ChatContainer.test.ts` 直接把 ChatProvider mock 掉），于是最要紧的两条
 * 一致性保证没有任何用例——回执丢了服务端会拒绝续跑，权限不回滚则「未能开始执行」
 * 的提示与实际授权状态相反。
 */

import type { PermissionOption, PermissionPreset } from '../types';
import type { PendingApproval } from './chat-message';
import type { ContextToolCall } from './chat-persistence';
import {
  addSessionPermissions,
  readSessionPermissions,
  writeSessionPermissions,
  type PermissionStorage,
} from './permissions';

/** 续跑一次审批请求需要的全部请求侧参数。 */
export interface ApprovalResumeParams {
  decisions: Record<string, boolean>;
  /**
   * 拒绝理由（`tool_call_id` → 理由）。只带被拒且 trim 后非空的条目；
   * 批准条目与空理由一律不发（服务端还会再强制忽略一遍，双保险）。
   */
  approvalReasons: Record<string, string>;
  toolCalls: ContextToolCall[];
  permissions: string[];
  /** 服务端签发的回执；老状态里没有就是 null（服务端会失败关闭）。 */
  approvalToken: string | null;
}

/**
 * 从卡片上的逐条理由里挑出真正要发的那部分：只留决定为拒绝（false）的条目，
 * trim 后为空的不带。
 *
 * 「全部拒绝」走的是另一条路（卡片的 `setAll` 会清掉已填理由），所以能走进
 * 这里的拒绝理由永远来自逐条拒绝时填的那一个输入框——这是已核定的取舍：
 * 批量拒绝不逐条收集理由。
 */
export function buildApprovalReasons(
  decisions: Record<string, boolean>,
  reasons: Record<string, string> | null | undefined,
): Record<string, string> {
  if (!reasons) return {};
  const picked: Record<string, string> = {};
  for (const [toolCallId, reason] of Object.entries(reasons)) {
    if (decisions[toolCallId] !== false) continue;
    const trimmed = reason.trim();
    if (trimmed) picked[toolCallId] = trimmed;
  }
  return picked;
}

/**
 * 把卡片上的待审批状态翻成续跑参数。
 *
 * token 与调用快照必须**原样**带回去：前者是服务端确认「这些 id 是我发的」的唯一凭据
 * （丢了只能重来一轮），后者是它重建「要续跑什么」的唯一来源。两者都从内存/库里的
 * 快照取，不在这里重新推导。
 */
export function buildApprovalResumeParams(
  approval: Pick<PendingApproval, 'toolCalls' | 'token'>,
  decisions: Record<string, boolean>,
  permissions: readonly string[],
  reasons?: Record<string, string> | null,
): ApprovalResumeParams {
  return {
    decisions,
    approvalReasons: buildApprovalReasons(decisions, reasons),
    toolCalls: approval.toolCalls.map((call) => ({
      tool_call_id: call.toolCallId,
      tool_name: call.toolName,
      args: call.argsText,
    })),
    permissions: [...permissions],
    approvalToken: approval.token ?? null,
  };
}

export interface ResumeApprovalWithPermissionsOptions {
  storage: PermissionStorage | null;
  sessionId: string;
  /** 「本次会话允许」要并入的权限键（卡片上所有这种选择的并集）。 */
  grants: readonly string[];
  catalog: readonly PermissionOption[];
  presets: readonly PermissionPreset[];
  defaults: readonly string[];
  /** 真正起跑；返回 false 表示没能开始（槽位被占等）。 */
  resume: (permissions: string[]) => Promise<boolean>;
}

/**
 * 先写会话权限，再带着它续跑；起跑失败时把权限写回点击前的选择。
 *
 * 不回滚的后果与提示文案正好相反：卡片说「未能开始执行」，而「本次会话允许」已经
 * 落进 localStorage，下一轮同类调用会静默跳过审批——用户以为自己什么都没批准。
 */
export async function resumeApprovalWithPermissions({
  storage,
  sessionId,
  grants,
  catalog,
  presets,
  defaults,
  resume,
}: ResumeApprovalWithPermissionsOptions): Promise<boolean> {
  const previous = readSessionPermissions(storage, sessionId, catalog, presets, defaults);
  const selection =
    grants.length > 0
      ? addSessionPermissions(storage, sessionId, grants, catalog, presets, defaults)
      : previous;

  const started = await resume(selection.permissions);
  if (!started && grants.length > 0) {
    writeSessionPermissions(storage, sessionId, previous);
  }
  return started;
}
