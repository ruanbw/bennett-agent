import 'fake-indexeddb/auto';

import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import { db } from '../db';
import type { MessageRecord, SessionRecord } from '../types';
import {
  loadRecentSuggestionSamples,
  requestStartSuggestions,
  sanitizeGeneratedSuggestions,
} from './start-suggestion-client';

interface StubResponse {
  ok?: boolean;
  status?: number;
  json?: () => Promise<unknown>;
}

function stubFetch(response: StubResponse) {
  const calls: { url: string; init?: RequestInit }[] = [];
  vi.stubGlobal(
    'fetch',
    vi.fn(async (url: string, init?: RequestInit) => {
      calls.push({ url, init });
      return {
        ok: response.ok ?? true,
        status: response.status ?? 200,
        json: response.json ?? (async () => ({})),
      };
    }),
  );
  return calls;
}

afterEach(() => {
  vi.unstubAllGlobals();
});

describe('sanitizeGeneratedSuggestions', () => {
  it('解析合法条目', () => {
    expect(
      sanitizeGeneratedSuggestions({
        suggestions: [
          { text: '查 React 最新版本', icon: 'search' },
          { text: '对比两种方案', icon: 'compare' },
        ],
      }),
    ).toEqual([
      { id: 'generated-0', text: '查 React 最新版本', icon: 'search' },
      { id: 'generated-1', text: '对比两种方案', icon: 'compare' },
    ]);
  });

  it('未知图标退回 concept，而不是丢整条', () => {
    const items = sanitizeGeneratedSuggestions({ suggestions: [{ text: '解释消息队列', icon: '无聊的图标' }] });

    expect(items).toEqual([{ id: 'generated-0', text: '解释消息队列', icon: 'concept' }]);
  });

  it('过滤空文案、非字符串与重复项（忽略大小写）', () => {
    const items = sanitizeGeneratedSuggestions({
      suggestions: [
        { text: '  ' },
        { text: 42 },
        { text: '写一组边界单测' },
        { text: '写一组边界单测' },
        { text: '写一组边界单测 ' },
        null,
      ],
    });

    expect(items.map((item) => item.text)).toEqual(['写一组边界单测']);
  });

  it('响应形状不对时返回空数组', () => {
    expect(sanitizeGeneratedSuggestions(null)).toEqual([]);
    expect(sanitizeGeneratedSuggestions({ suggestions: 'nope' })).toEqual([]);
    expect(sanitizeGeneratedSuggestions({})).toEqual([]);
  });

  it('最多收 6 条', () => {
    const items = sanitizeGeneratedSuggestions({
      suggestions: Array.from({ length: 10 }, (_, index) => ({ text: `建议 ${index}` })),
    });

    expect(items).toHaveLength(6);
  });
});

describe('requestStartSuggestions', () => {
  const sample = {
    title: '向量库选型',
    messages: [{ role: 'user' as const, content: '我们在选向量数据库' }],
  };

  it('请求体携带能力旗标与排除项', async () => {
    const calls = stubFetch({
      json: async () => ({ suggestions: [{ text: '对比两种缓存方案', icon: 'compare' }] }),
    });

    const items = await requestStartSuggestions({
      model: 'auto/x',
      samples: [sample],
      webSearchAvailable: false,
      sandboxAvailable: true,
      exclude: ['上一批建议'],
    });

    expect(items.map((item) => item.text)).toEqual(['对比两种缓存方案']);
    expect(calls[0].url).toBe('/api/chat/suggestions');
    expect(calls[0].init?.method).toBe('POST');
    expect(JSON.parse(String(calls[0].init?.body))).toEqual({
      model: 'auto/x',
      recent: [sample],
      web_search: false,
      sandbox: true,
      exclude: ['上一批建议'],
    });
  });

  it('非 2xx 返回空数组（调用方用内置示例兜底）', async () => {
    stubFetch({ ok: false, status: 503 });

    await expect(
      requestStartSuggestions({
        model: null,
        samples: [sample],
        webSearchAvailable: true,
        sandboxAvailable: false,
      }),
    ).resolves.toEqual([]);
  });

  it('网络异常同样静默降级', async () => {
    vi.stubGlobal(
      'fetch',
      vi.fn(async () => {
        throw new TypeError('network down');
      }),
    );

    await expect(
      requestStartSuggestions({
        model: null,
        samples: [sample],
        webSearchAvailable: true,
        sandboxAvailable: false,
      }),
    ).resolves.toEqual([]);
  });
});

describe('loadRecentSuggestionSamples', () => {
  const session = (id: string, updatedAt: number, title = `会话 ${id}`): SessionRecord => ({
    id,
    title,
    createdAt: updatedAt - 1,
    updatedAt,
  });

  const message = (
    id: string,
    sessionId: string,
    role: MessageRecord['role'],
    content: string,
    createdAt: number,
  ): MessageRecord => ({ id, sessionId, role, content, createdAt });

  beforeEach(async () => {
    await db.sessions.clear();
    await db.messages.clear();
  });

  it('从本地库读出最近会话，排除当前会话', async () => {
    await db.sessions.bulkAdd([session('s1', 10), session('s2', 20), session('current', 30)]);
    await db.messages.bulkAdd([
      message('m1', 's1', 'user', '旧会话的问题', 1),
      message('m2', 's2', 'user', '新会话的问题', 2),
      message('m3', 'current', 'user', '空会话里的草稿', 3),
    ]);

    const samples = await loadRecentSuggestionSamples('current');

    expect(samples).toEqual([
      { title: '会话 s2', messages: [{ role: 'user', content: '新会话的问题' }] },
      { title: '会话 s1', messages: [{ role: 'user', content: '旧会话的问题' }] },
    ]);
  });

  it('没有历史会话时返回空数组', async () => {
    await expect(loadRecentSuggestionSamples(null)).resolves.toEqual([]);
  });
});
