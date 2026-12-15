import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import {
  COMPOSER_DRAFT_KEY,
  MAX_DRAFT_CHARS,
  cancelPendingDraft,
  clearComposerDrafts,
  flushPendingDraft,
  MAX_DRAFTS,
  readDraft,
  readDraftIncludingPending,
  readDrafts,
  scheduleDraftWrite,
  writeDraft,
  shouldClearDraft,
} from './composer-draft';
import { DRAFT_WRITE_DEBOUNCE_MS } from './constants';
import { isBlankDraft } from './session-list';

/** 内存版 localStorage；可注入抛错。 */
function makeStorage(initial: Record<string, string> = {}, options: { failWrites?: boolean } = {}) {
  const data = new Map(Object.entries(initial));
  return {
    data,
    getItem: (key: string) => data.get(key) ?? null,
    setItem: (key: string, value: string) => {
      if (options.failWrites) throw new Error('QuotaExceededError');
      data.set(key, value);
    },
    removeItem: (key: string) => {
      data.delete(key);
    },
  };
}

describe('输入框草稿', () => {
  it('写入后能按会话读回来，不同会话互不干扰', () => {
    const storage = makeStorage();

    writeDraft(storage, 's1', '第一句话', 1_000);
    writeDraft(storage, 's2', '第二句话', 2_000);

    expect(readDraft(storage, 's1')).toBe('第一句话');
    expect(readDraft(storage, 's2')).toBe('第二句话');
    expect(readDraft(storage, 's3')).toBe('');
  });

  it('清空内容等于删除草稿（发送成功后输入框会为空）', () => {
    const storage = makeStorage();
    writeDraft(storage, 's1', '草稿', 1_000);

    writeDraft(storage, 's1', '   ', 2_000);

    expect(readDraft(storage, 's1')).toBe('');
    expect(readDrafts(storage)).toEqual({});
  });

  it('超长粘贴不存，并清掉旧条目（不能把配额吃满）', () => {
    const storage = makeStorage();
    writeDraft(storage, 's1', '短草稿', 1_000);

    writeDraft(storage, 's1', 'x'.repeat(MAX_DRAFT_CHARS + 1), 2_000);

    expect(readDraft(storage, 's1')).toBe('');
  });

  it('只保留最近的 MAX_DRAFTS 个会话', () => {
    const storage = makeStorage();

    for (let index = 0; index < MAX_DRAFTS + 5; index += 1) {
      writeDraft(storage, `s${index}`, `内容${index}`, 1_000 + index);
    }

    const drafts = readDrafts(storage);
    expect(Object.keys(drafts)).toHaveLength(MAX_DRAFTS);
    // 最早的五条被淘汰
    expect(drafts.s0).toBeUndefined();
    expect(drafts[`s${MAX_DRAFTS + 4}`]).toEqual({ text: `内容${MAX_DRAFTS + 4}`, at: 1_000 + MAX_DRAFTS + 4 });
  });

  it('存储里是坏 JSON / 脏数据时当作没有草稿，不抛异常', () => {
    const broken = makeStorage({ [COMPOSER_DRAFT_KEY]: '{not json' });
    expect(readDrafts(broken)).toEqual({});

    const dirty = makeStorage({
      [COMPOSER_DRAFT_KEY]: JSON.stringify({ s1: { text: 42 }, s2: { text: 'ok' }, '': { text: 'x' } }),
    });
    expect(readDrafts(dirty)).toEqual({ s2: { text: 'ok', at: 0 } });
  });

  it('读/写抛异常时静默降级（隐私模式下输入框仍然要能用）', () => {
    vi.spyOn(console, 'warn').mockImplementation(() => {});
    const failingRead = {
      getItem: () => {
        throw new Error('SecurityError');
      },
      setItem: () => {},
    };
    expect(readDrafts(failingRead)).toEqual({});

    const failingWrite = makeStorage({}, { failWrites: true });
    expect(() => writeDraft(failingWrite, 's1', '内容')).not.toThrow();
  });
});

describe('clearComposerDrafts（L-06）', () => {
  it('登出后草稿不再可读', () => {
    const storage = makeStorage();
    writeDraft(storage, 's1', '没发送的敏感文本', 1_000);

    clearComposerDrafts(storage);

    expect(readDraft(storage, 's1')).toBe('');
    expect(storage.data.has(COMPOSER_DRAFT_KEY)).toBe(false);
  });

  it('存储不支持 removeItem 时退化为写空对象，不抛错', () => {
    const storage = makeStorage({ [COMPOSER_DRAFT_KEY]: JSON.stringify({ s1: { text: 'x', at: 1 } }) });

    clearComposerDrafts(storage);

    expect(readDrafts(storage)).toEqual({});
  });

  it('存储访问抛错时不影响登出流程', () => {
    const storage = {
      getItem: () => null,
      setItem: () => {
        throw new Error('SecurityError');
      },
    };

    expect(() => clearComposerDrafts(storage)).not.toThrow();
  });
});

describe('shouldClearDraft', () => {
  it('同一会话从有内容变空 → 删草稿（发送成功后程序化清空）', () => {
    expect(
      shouldClearDraft({ sessionId: 'sess_a', empty: false }, { sessionId: 'sess_a', empty: true }),
    ).toBe(true);
  });

  it('换会话不算：从 A（有内容）切到 B（空）不能删 B 的草稿', () => {
    expect(
      shouldClearDraft({ sessionId: 'sess_a', empty: false }, { sessionId: 'sess_b', empty: true }),
    ).toBe(false);
  });

  it('一直是空 / 从空变有内容 → 不动草稿', () => {
    expect(
      shouldClearDraft({ sessionId: 'sess_a', empty: true }, { sessionId: 'sess_a', empty: true }),
    ).toBe(false);
    expect(
      shouldClearDraft({ sessionId: 'sess_a', empty: true }, { sessionId: 'sess_a', empty: false }),
    ).toBe(false);
  });

  it('没有会话 id（空会话页）→ 不删', () => {
    expect(
      shouldClearDraft({ sessionId: null, empty: false }, { sessionId: null, empty: true }),
    ).toBe(false);
  });
});

describe('防抖窗口里的草稿：切会话判空不能把它当空占位', () => {
  const blankSession = { deleted: false, isPinned: 0 };

  beforeEach(() => {
    vi.useFakeTimers();
  });

  afterEach(() => {
    // 清掉模块级待写草稿与定时器，避免串到下一个用例
    flushPendingDraft(null);
    vi.unstubAllGlobals();
    vi.useRealTimers();
  });

  it('输入后 300ms 内切走：判空能读到待落盘草稿，会话不会被删掉', () => {
    const storage = makeStorage();
    vi.stubGlobal('window', { localStorage: storage });

    scheduleDraftWrite('s1', '还没写完的问题');

    // 防抖还没触发：localStorage 里是空的，原实现只读这里就会把会话判成空占位
    expect(readDraft(storage, 's1')).toBe('');
    const pending = readDraftIncludingPending(storage, 's1');
    expect(pending).toBe('还没写完的问题');
    // isBlankDraft=false 即 discardBlankSession 不会把它墓碑掉
    expect(isBlankDraft(blankSession, 0, false, pending.trim().length > 0)).toBe(false);

    // 300ms 之后才真正落盘
    vi.advanceTimersByTime(DRAFT_WRITE_DEBOUNCE_MS - 1);
    expect(readDraft(storage, 's1')).toBe('');
    vi.advanceTimersByTime(1);
    expect(readDraft(storage, 's1')).toBe('还没写完的问题');
    expect(readDraftIncludingPending(storage, 's1')).toBe('还没写完的问题');
  });

  it('切到别的会话不会误用待写草稿：那里确实没内容就仍然算空占位', () => {
    const storage = makeStorage();
    scheduleDraftWrite('s1', '只在 s1 里');

    expect(readDraftIncludingPending(storage, 's2')).toBe('');
    expect(isBlankDraft(blankSession, 0, false, false)).toBe(true);
  });

  it('清空/发送丢弃待写草稿后，迟到的定时器不会把已清掉的内容写回来', () => {
    const storage = makeStorage();
    vi.stubGlobal('window', { localStorage: storage });

    scheduleDraftWrite('s1', '要清掉的内容');
    cancelPendingDraft('s1');
    vi.advanceTimersByTime(DRAFT_WRITE_DEBOUNCE_MS);

    expect(readDraft(storage, 's1')).toBe('');
    expect(readDraftIncludingPending(storage, 's1')).toBe('');
  });
});
