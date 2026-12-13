import { afterEach, describe, expect, it, vi } from 'vitest';

import {
  MONTHLY_USAGE_TIMEOUT_MS,
  billedTokenTotal,
  fetchMonthlyUsage,
  parseMonthlyUsage,
} from './usage';
import { formatExactTokens } from './session-stats';

/**
 * 本月用量（`/api/usage/me`）的纯逻辑：响应守卫 + 计费合计口径 + 失败降级。
 *
 * 守卫的立场和沙箱客户端一样：服务端返回的是外部输入，代理/网关改写或后端滚动升级
 * 时字段可能缺失或变味。认不出来的整份响应返回 null（整节隐藏），而不是把 undefined
 * 透传给渲染层炸出 NaN。口径的另一半是「缓存只单列」——这里有专门用例盯着
 * `billedTokenTotal` 不把缓存子集加进主数字。
 */

const VALID = {
  month: '2026-12',
  prompt_tokens: 1000,
  completion_tokens: 250,
  cache_read_tokens: 400,
  turns: 3,
  by_model: [
    {
      model: 'deepseek/chat',
      prompt_tokens: 700,
      completion_tokens: 100,
      cache_read_tokens: 300,
      turns: 2,
    },
    {
      model: 'openai/gpt-x',
      prompt_tokens: 300,
      completion_tokens: 150,
      cache_read_tokens: 100,
      turns: 1,
    },
  ],
};

afterEach(() => {
  vi.unstubAllGlobals();
});

describe('parseMonthlyUsage：完整响应', () => {
  it('顶层合计与 by_model 都照单保留（字段名与后端同名，不改名）', () => {
    const parsed = parseMonthlyUsage(VALID);

    expect(parsed).toMatchObject({
      month: '2026-12',
      prompt_tokens: 1000,
      completion_tokens: 250,
      cache_read_tokens: 400,
      turns: 3,
    });
    expect(parsed?.by_model).toHaveLength(2);
    expect(parsed?.by_model[0]).toMatchObject({ model: 'deepseek/chat', turns: 2 });
  });

  it('by_model 按计费合计（prompt+completion）降序：用量大的在最前面', () => {
    const parsed = parseMonthlyUsage({
      ...VALID,
      by_model: [...VALID.by_model].reverse(),
    });

    // deepseek 两项和 800 > openai 的 450，与输入顺序无关
    expect(parsed?.by_model.map((row) => row.model)).toEqual([
      'deepseek/chat',
      'openai/gpt-x',
    ]);
  });

  it('排序不把缓存子集算进合计：缓存再大也不改变名次', () => {
    const parsed = parseMonthlyUsage({
      ...VALID,
      by_model: [
        // 两项和只有 100，但缓存子集 999_999——若误加进合计它会排到第一
        { model: 'a/cached', prompt_tokens: 60, completion_tokens: 40, cache_read_tokens: 999_999, turns: 9 },
        { model: 'b/plain', prompt_tokens: 150, completion_tokens: 100, cache_read_tokens: 0, turns: 1 },
      ],
    });

    expect(parsed?.by_model.map((row) => row.model)).toEqual(['b/plain', 'a/cached']);
  });
});

describe('parseMonthlyUsage：缺字段与坏数据的降级', () => {
  it('顶层任一计数缺失就认不出这份账本，整份返回 null（不显示假的 0）', () => {
    for (const field of ['prompt_tokens', 'completion_tokens', 'cache_read_tokens', 'turns'] as const) {
      const broken = { ...VALID };
      delete broken[field];
      expect(parseMonthlyUsage(broken), field).toBeNull();
    }
  });

  it('负数与非有限数视为坏数据，整份返回 null', () => {
    expect(parseMonthlyUsage({ ...VALID, prompt_tokens: -1 })).toBeNull();
    expect(parseMonthlyUsage({ ...VALID, turns: Number.NaN })).toBeNull();
    expect(parseMonthlyUsage({ ...VALID, completion_tokens: '250' })).toBeNull();
  });

  it('month 形状不对（缺失/不是 YYYY-MM/月份越界）返回 null', () => {
    expect(parseMonthlyUsage({ ...VALID, month: '2026-13' })).toBeNull();
    expect(parseMonthlyUsage({ ...VALID, month: '2026/12' })).toBeNull();
    const { month: _drop, ...withoutMonth } = VALID;
    expect(parseMonthlyUsage(withoutMonth)).toBeNull();
  });

  it('整体不是对象时返回 null', () => {
    expect(parseMonthlyUsage(null)).toBeNull();
    expect(parseMonthlyUsage('nope')).toBeNull();
    expect(parseMonthlyUsage([VALID])).toBeNull();
  });

  it('by_model 缺失或不是数组只退化成空列表，顶层合计照常可用', () => {
    const { by_model: _drop, ...withoutByModel } = VALID;

    expect(parseMonthlyUsage(withoutByModel)?.by_model).toEqual([]);
    expect(parseMonthlyUsage({ ...VALID, by_model: 'deepseek/chat' })?.by_model).toEqual([]);
    expect(parseMonthlyUsage(withoutByModel)?.prompt_tokens).toBe(1000);
  });

  it('by_model 的坏条目（没路由键、计数非法）被丢掉，好条目保留', () => {
    const parsed = parseMonthlyUsage({
      ...VALID,
      by_model: [
        { prompt_tokens: 1, completion_tokens: 1, cache_read_tokens: 0, turns: 1 },
        { model: 'x/y', prompt_tokens: -5, completion_tokens: 1, cache_read_tokens: 0, turns: 1 },
        'not-an-object',
        VALID.by_model[0],
      ],
    });

    expect(parsed?.by_model.map((row) => row.model)).toEqual(['deepseek/chat']);
  });
});

describe('billedTokenTotal：计费口径合计', () => {
  it('主数字 = prompt + completion，缓存子集不重复计入', () => {
    const totals = { prompt_tokens: 1000, completion_tokens: 250, cache_read_tokens: 400 };

    // 1250 而不是 1650：缓存命中是 prompt 的子集，再加一遍就是同一段输入算两次钱
    expect(billedTokenTotal(totals)).toBe(1250);
  });

  it('大数与既有精确格式化（千分位）衔接：十亿级账本原样显示', () => {
    const total = billedTokenTotal({
      prompt_tokens: 1_000_000_000,
      completion_tokens: 234_567_890,
    });

    expect(total).toBe(1_234_567_890);
    expect(formatExactTokens(total)).toBe('1,234,567,890');
    expect(formatExactTokens(0)).toBe('0');
  });
});

describe('fetchMonthlyUsage：取数与失败降级', () => {
  /** 记录请求并返回最小 Response 形状；apiFetch 只读 ok/status/json。 */
  function stubFetch(response: { ok?: boolean; status?: number; json?: () => Promise<unknown> }) {
    const calls: Array<{ url: string; init: RequestInit | undefined }> = [];
    vi.stubGlobal(
      'fetch',
      vi.fn(async (url: string, init?: RequestInit) => {
        calls.push({ url, init });
        return {
          ok: response.ok ?? true,
          status: response.status ?? 200,
          json: response.json ?? (async () => VALID),
        };
      }),
    );
    return calls;
  }

  it('打到 /api/usage/me 且带 cookie 与超时；不传 month（窗口由后端默认）', async () => {
    const calls = stubFetch({});

    const usage = await fetchMonthlyUsage();

    expect(usage?.month).toBe('2026-12');
    expect(calls).toHaveLength(1);
    expect(calls[0].url).toBe('/api/usage/me');
    // 跨域部署下没有 credentials 就拿不到登录态
    expect(calls[0].init?.credentials).toBe('include');
    // 超时守卫的 signal 存在即证明 timeoutMs 已生效（apiFetch 内部合成 signal）
    expect(calls[0].init?.signal).toBeInstanceOf(AbortSignal);
    expect(MONTHLY_USAGE_TIMEOUT_MS).toBeGreaterThan(0);
  });

  it('非 200 一律降级为 null，不抛（调用方整节隐藏，不弹错误条）', async () => {
    stubFetch({ ok: false, status: 500 });

    await expect(fetchMonthlyUsage()).resolves.toBeNull();
  });

  it('网络失败/超时同样降级为 null', async () => {
    vi.stubGlobal(
      'fetch',
      vi.fn(async () => {
        throw new TypeError('Failed to fetch');
      }),
    );

    await expect(fetchMonthlyUsage()).resolves.toBeNull();
  });

  it('响应体不是合法 JSON 或形状不对，同样降级为 null', async () => {
    stubFetch({
      json: async () => {
        throw new SyntaxError('Unexpected token');
      },
    });
    await expect(fetchMonthlyUsage()).resolves.toBeNull();

    stubFetch({ json: async () => ({ month: '2026-12' }) });
    await expect(fetchMonthlyUsage()).resolves.toBeNull();
  });
});
