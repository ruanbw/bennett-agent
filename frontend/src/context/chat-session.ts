/**
 * 当前会话的上下文（与 `clarification-context.ts` 同一种形态：context 与 hook 同文件）。
 *
 * 值由 `ChatProvider` 提供；消费者有三类：
 *   - 会话级提示条（`ChatSessionNotices`，需要 sessionId 去查 run 状态）；
 *   - 输入框草稿（按会话保存，需要知道「现在是在哪个会话里打字」）；
 *   - 消息列表（需要知道「本地那轮回读完了没」，否则切会话时会先闪一屏空态）。
 */

import { createContext, useContext } from 'react';

export interface ChatSessionContextValue {
  sessionId: string;
  /** 一次性的用户可见提示（发送未成功等）；null 表示没有。 */
  notice: string | null;
  dismissNotice: () => void;
  /**
   * 本会话的历史消息是否已经读完（含「读失败」：失败也算读完，否则永远停在占位）。
   *
   * 没有它，`thread.messages.length === 0` 在切换会话的首帧同样成立：IndexedDB 异步
   * 回读期间界面先把「今天有什么可以帮您？」与起步建议整块渲出来，读完后又被整段
   * 替换——用户看到的是一次空对话↔对话的跳动，长会话还会先停在顶部。
   */
  messagesLoaded: boolean;
}

export const ChatSessionContext = createContext<ChatSessionContextValue | null>(null);

/**
 * 当前会话 id；不在 ChatProvider 里（理论上不该发生）时返回 null。
 *
 * 返回 null 而不是抛错：调用方（输入框草稿）拿不到 id 只是「不保存草稿」，
 * 不该让整个输入框崩掉。
 */
export function useChatSessionId(): string | null {
  return useContext(ChatSessionContext)?.sessionId ?? null;
}

/**
 * 本会话的历史消息是否已读完；不在 ChatProvider 里时返回 true。
 *
 * 不在 Provider 里意味着「没有会话在加载」，这时把空态当成真空态更安全——返回 false
 * 会让所有脱离 Provider 的渲染（测试、单独渲染 Thread）永远看不到欢迎页。
 */
export function useChatSessionMessagesLoaded(): boolean {
  return useContext(ChatSessionContext)?.messagesLoaded ?? true;
}
