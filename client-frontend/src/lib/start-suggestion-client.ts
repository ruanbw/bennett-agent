/**
 * 起步建议的客户端：从本地库取最近会话样本，再请服务端按这些样本生成建议。
 *
 * 失败策略是**静默**的：这是装饰性数据，任何异常都退回空数组，由 `useStartSuggestions`
 * 换成内置示例。用户永远不该因为「推荐生成失败」看到报错，更不该被挡住开始对话。
 */

import { db } from '../db';
import type { MessageRecord, SessionRecord } from '../types';
import { apiFetch } from './api';
import {
  buildSuggestionSamples,
  SUGGESTION_SAMPLE_SESSIONS,
  type SuggestionSample,
} from './start-suggestion-source';
import { isStartSuggestionIcon, type StartSuggestion } from './start-suggestions';

/**
 * 请求超时：服务端生成预算是 10s，这里给排队与网络留一倍余量。
 *
 * 建议会随模型返回更新界面，没有超时的话请求失败前用户一直看着内置示例——不算坏，
 * 但一个永远挂着的请求会占着连接与组件状态，没必要。
 */
export const SUGGESTIONS_TIMEOUT_MS = 20_000;

/** 服务端最多回 6 条（前端 2×2 展示 4 条，其余留给「换一批」本地翻页）。 */
export const MAX_GENERATED_SUGGESTIONS = 6;
/** 与服务端 `MAX_SUGGESTION_CHARS` 保持一致：服务端已经裁过，这里只做渲染层兜底。 */
export const MAX_GENERATED_SUGGESTION_CHARS = 80;

/**
 * 读取最近会话的消息，组装成生成建议用的样本。
 *
 * 一次只读最近几段会话（`SUGGESTION_SAMPLE_SESSIONS`），复用 `sessionId` 索引而不是
 * 全表扫描；每段会话读全部消息再由纯函数取最后一轮——和切换会话时 `loadSessionMessages`
 * 的读法一致，不额外发明一套查询。
 */
export async function loadRecentSuggestionSamples(
  currentSessionId: string | null,
): Promise<SuggestionSample[]> {
  const sessions: SessionRecord[] = await db.sessions.toArray();
  const recent = sessions
    .filter((session) => !session.deleted && session.id !== currentSessionId)
    .sort((a, b) => b.updatedAt - a.updatedAt)
    .slice(0, SUGGESTION_SAMPLE_SESSIONS);

  const entries = await Promise.all(
    recent.map(
      async (session) =>
        [session.id, await db.messages.where('sessionId').equals(session.id).toArray()] as const,
    ),
  );

  return buildSuggestionSamples(recent, new Map<string, MessageRecord[]>(entries), currentSessionId);
}

export interface RequestStartSuggestionsParams {
  model: string | null;
  samples: SuggestionSample[];
  webSearchAvailable: boolean;
  sandboxAvailable: boolean;
  /** 「换一批」时带上上一批文案，让模型避开重复。 */
  exclude?: string[];
  signal?: AbortSignal;
}

/**
 * 请服务端生成建议；任何失败都返回空数组。
 *
 * 入参里的能力旗标决定模型推荐什么：没有联网搜索时不该出现「查最新资料」，
 * 没有「我的电脑」时不该出现「跑段代码」。
 */
export async function requestStartSuggestions({
  model,
  samples,
  webSearchAvailable,
  sandboxAvailable,
  exclude = [],
  signal,
}: RequestStartSuggestionsParams): Promise<StartSuggestion[]> {
  try {
    const response = await apiFetch('/api/chat/suggestions', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        model,
        recent: samples,
        web_search: webSearchAvailable,
        sandbox: sandboxAvailable,
        exclude,
      }),
      timeoutMs: SUGGESTIONS_TIMEOUT_MS,
      signal,
    });
    if (!response.ok) return [];
    return sanitizeGeneratedSuggestions(await response.json());
  } catch (error) {
    // 用户取消请求也会走到这里；与真正的失败一样按「没有生成结果」处理。
    console.warn('生成起步建议失败，使用内置示例:', error);
    return [];
  }
}

/**
 * 收窄服务端响应。响应是不可信输入：代理的错误页、老服务端的字段都可能在。
 *
 * - 文案只认非空字符串，长度按渲染上限裁剪（不是身份校验，服务端已经裁过一遍）；
 * - 图标不认识就退回 `concept`：文案可用，图标只是装饰；
 * - 去重后再截断条数——重复的按钮比少一条更让人困惑。
 */
export function sanitizeGeneratedSuggestions(data: unknown): StartSuggestion[] {
  const record = (data ?? {}) as { suggestions?: unknown };
  if (!Array.isArray(record.suggestions)) return [];

  const items: StartSuggestion[] = [];
  const seen = new Set<string>();

  for (const entry of record.suggestions) {
    if (!entry || typeof entry !== 'object') continue;
    const { text, icon } = entry as { text?: unknown; icon?: unknown };
    if (typeof text !== 'string') continue;

    const cleaned = text.replace(/\s+/g, ' ').trim();
    if (cleaned.length < 2 || cleaned.length > MAX_GENERATED_SUGGESTION_CHARS) continue;

    const key = cleaned.toLowerCase();
    if (seen.has(key)) continue;
    seen.add(key);

    items.push({
      id: `generated-${items.length}`,
      text: cleaned,
      icon: isStartSuggestionIcon(icon) ? icon : 'concept',
    });
    if (items.length >= MAX_GENERATED_SUGGESTIONS) break;
  }

  return items;
}
