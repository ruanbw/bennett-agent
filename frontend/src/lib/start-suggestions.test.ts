import { describe, expect, it } from 'vitest';

import {
  START_SUGGESTIONS,
  availableStartSuggestions,
  hasMoreGeneratedSuggestions,
  padStartSuggestions,
  pickStartSuggestions,
} from './start-suggestions';

describe('availableStartSuggestions', () => {
  it('没有联网搜索时把依赖搜索的示例整条剔除，而不是留个点不动的空壳', () => {
    const available = availableStartSuggestions(false);

    expect(available.length).toBeGreaterThan(0);
    expect(available.some((suggestion) => suggestion.requiresWebSearch)).toBe(false);
  });

  it('联网搜索可用时补回搜索示例', () => {
    const withSearch = availableStartSuggestions(true);
    const withoutSearch = availableStartSuggestions(false);

    expect(withSearch.map((suggestion) => suggestion.id)).toContain('search-industry');
    // 「我的电脑」未启用时不能推荐「跑段代码」：点开只会得到一句「没有执行环境」
    expect(availableStartSuggestions(false, false).map((s) => s.id)).not.toContain(
      'run-on-my-computer',
    );
    expect(availableStartSuggestions(false, true).map((s) => s.id)).toContain(
      'run-on-my-computer',
    );
    expect(withSearch.length).toBeGreaterThan(withoutSearch.length);
  });
});

describe('pickStartSuggestions', () => {
  it('默认取 4 条，且同一批内不重复', () => {
    const batch = pickStartSuggestions(false);

    expect(batch).toHaveLength(4);
    expect(new Set(batch.map((suggestion) => suggestion.id)).size).toBe(4);
  });

  it('联网不可用时，任何一批都不包含搜索示例（包括还没拿到能力清单的默认值）', () => {
    for (let offset = 0; offset < 20; offset += 1) {
      expect(pickStartSuggestions(false, offset).some((suggestion) => suggestion.requiresWebSearch)).toBe(false);
    }
  });

  it('换一批会轮转到不同的一批，连续点击能覆盖整个池子', () => {
    const first = pickStartSuggestions(true, 0);
    const second = pickStartSuggestions(true, first.length);

    expect(second.map((suggestion) => suggestion.id)).not.toEqual(first.map((suggestion) => suggestion.id));

    const all = availableStartSuggestions(true);
    const seen = new Set<string>();
    for (let offset = 0; offset < all.length; offset += 4) {
      for (const suggestion of pickStartSuggestions(true, offset)) seen.add(suggestion.id);
    }
    expect(seen.size).toBe(all.length);
  });

  it('offset 支持负数与越界（循环取）', () => {
    const all = availableStartSuggestions(false);

    expect(pickStartSuggestions(false, -1).map((suggestion) => suggestion.id)).toEqual(
      [all[all.length - 1], all[0], all[1], all[2]].map((suggestion) => suggestion.id),
    );
    expect(pickStartSuggestions(false, all.length).map((suggestion) => suggestion.id)).toEqual(
      all.slice(0, 4).map((suggestion) => suggestion.id),
    );
  });

  it('count 超过池子长度时不重复、不补空', () => {
    const all = availableStartSuggestions(false);

    expect(pickStartSuggestions(false, 0, 100)).toHaveLength(all.length);
    expect(pickStartSuggestions(false, 0, 0)).toEqual([]);
  });
});

describe('padStartSuggestions', () => {
  const dynamic = (text: string) => ({ id: `generated-${text}`, text, icon: 'concept' as const });
  const pool = availableStartSuggestions(false);

  it('个性化结果不足一屏时用内置示例补齐，并按文案去重', () => {
    // 拿一条与内置池同文案的建议：补位项不能再摆一遍同一句话
    const duplicated = pool[0];
    const screen = padStartSuggestions([duplicated, dynamic('对比两种缓存方案')], pool);

    expect(screen).toHaveLength(4);
    expect(screen.slice(0, 2).map((s) => s.text)).toEqual([
      duplicated.text,
      '对比两种缓存方案',
    ]);
    expect(new Set(screen.map((s) => s.text)).size).toBe(screen.length);
  });

  it('已经够一屏就原样截断，不混入内置示例', () => {
    const primary = Array.from({ length: 6 }, (_, index) => dynamic(`建议 ${index}`));

    expect(padStartSuggestions(primary, pool).map((s) => s.text)).toEqual([
      '建议 0',
      '建议 1',
      '建议 2',
      '建议 3',
    ]);
  });

  it('空结果 + count 为 0 的边界', () => {
    expect(padStartSuggestions([], pool, 0)).toEqual([]);
    expect(padStartSuggestions([], [])).toEqual([]);
  });
});

describe('hasMoreGeneratedSuggestions', () => {
  const items = Array.from({ length: 6 }, (_, index) => ({
    id: `generated-${index}`,
    text: `建议 ${index}`,
    icon: 'concept' as const,
  }));

  it('还有未展示的下一页时为 true', () => {
    expect(hasMoreGeneratedSuggestions(items, 0)).toBe(true);
  });

  it('展示完最后不足一屏的条目后为 false', () => {
    expect(hasMoreGeneratedSuggestions(items, 4)).toBe(false);
  });

  it('不足一屏时没有下一页', () => {
    expect(hasMoreGeneratedSuggestions(items.slice(0, 3), 0)).toBe(false);
  });
});

describe('建议池数据本身', () => {
  it('文案与 id 都唯一且非空（React key 与展示都依赖它们）', () => {
    const texts = START_SUGGESTIONS.map((suggestion) => suggestion.text.trim());
    const ids = START_SUGGESTIONS.map((suggestion) => suggestion.id);

    expect(texts.every((text) => text.length > 0)).toBe(true);
    expect(new Set(texts).size).toBe(texts.length);
    expect(new Set(ids).size).toBe(ids.length);
  });
});
