/**
 * 生成起步建议的输入样本：从本地最近会话里摘「标题 + 最后一轮问答」。
 *
 * 为什么不把整份历史发上去：判断「他最近在忙什么」只需要标题和最后一轮，整份历史既贵
 * 又没必要，还会把很久以前的话题重新拉回推荐里。
 *
 * 这是纯函数模块（不碰 Dexie / 网络）：node 环境的 vitest 可以直接覆盖排序、截断与
 * 「跳过当前空会话」这些容易写错的规则。
 */

import type { ChatRole, MessageRecord, SessionRecord } from '../types';

/** 参考几段最近会话。与服务端 `MAX_RECENT_CONVERSATIONS` 的八条上限留了余量。 */
export const SUGGESTION_SAMPLE_SESSIONS = 6;
export const SUGGESTION_SAMPLE_TITLE_CHARS = 80;
/** 单条样本消息的字符上限；与服务端 `MAX_SAMPLE_MESSAGE_CHARS`（400）留余量。 */
export const SUGGESTION_SAMPLE_MESSAGE_CHARS = 300;

export interface SuggestionSampleMessage {
  role: ChatRole;
  content: string;
}

export interface SuggestionSample {
  title: string;
  messages: SuggestionSampleMessage[];
}

/** 换行与连续空白压成单空格：建议是单行文案，多行只会在 prompt 里浪费位置。 */
function collapse(text: string): string {
  return text.replace(/\s+/g, ' ').trim();
}

function clip(text: string, max: number): string {
  return text.length > max ? text.slice(0, max) : text;
}

/**
 * 构造样本：按 updatedAt 从新到旧取若干段会话，各自带上最后一轮 user / assistant 消息。
 *
 * 几条刻意的规则：
 * - 排除当前会话（刚打开的空会话没有任何信息，还会把「新建对话」本身当成话题）；
 * - 排除墓碑（同步用的删除标记，不是会话）；
 * - 消息按 `createdAt` 排序：样本只用于「最近聊了什么」，不需要复现服务端 seq 的权威顺序；
 * - 只取最后一条 user 与最后一条 assistant：中间过程对推断话题没有额外价值；
 * - 标题和消息两样都空的会话直接丢掉——它对推荐没有任何信息量。
 */
export function buildSuggestionSamples(
  sessions: readonly SessionRecord[],
  messagesBySession: ReadonlyMap<string, readonly MessageRecord[]>,
  currentSessionId: string | null,
  limit = SUGGESTION_SAMPLE_SESSIONS,
): SuggestionSample[] {
  return sessions
    .filter((session) => !session.deleted && session.id !== currentSessionId)
    .sort((a, b) => b.updatedAt - a.updatedAt)
    .slice(0, limit)
    .map((session) => {
      const messages = [...(messagesBySession.get(session.id) ?? [])].sort(
        (a, b) => a.createdAt - b.createdAt,
      );
      return { session, messages };
    })
    .map(({ session, messages }) => {
      const usable = messages.filter((message) => collapse(message.content).length > 0);
      const lastUser = [...usable].reverse().find((message) => message.role === 'user');
      const lastAssistant = [...usable].reverse().find((message) => message.role === 'assistant');
      const picked = [lastUser, lastAssistant]
        .filter((message): message is MessageRecord => Boolean(message))
        .sort((a, b) => a.createdAt - b.createdAt);

      return {
        title: clip(collapse(session.title ?? ''), SUGGESTION_SAMPLE_TITLE_CHARS),
        messages: picked.map((message) => ({
          role: message.role,
          content: clip(collapse(message.content), SUGGESTION_SAMPLE_MESSAGE_CHARS),
        })),
      };
    })
    .filter((sample) => sample.title.length > 0 || sample.messages.length > 0);
}
