import { describe, expect, it } from 'vitest';

import type { MessageRecord, SessionRecord } from '../types';
import {
  buildSuggestionSamples,
  SUGGESTION_SAMPLE_MESSAGE_CHARS,
  SUGGESTION_SAMPLE_TITLE_CHARS,
} from './start-suggestion-source';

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

function build(sessions: SessionRecord[], bySession: Record<string, MessageRecord[]>, current: string | null) {
  return buildSuggestionSamples(sessions, new Map(Object.entries(bySession)), current);
}

describe('buildSuggestionSamples', () => {
  it('按更新时间从新到旧取会话，并排除当前会话与墓碑', () => {
    const sessions = [
      session('old', 10),
      session('current', 100),
      { ...session('deleted', 90), deleted: true },
      session('new', 50),
    ];

    const samples = build(sessions, {}, 'current');

    expect(samples.map((sample) => sample.title)).toEqual(['会话 new', '会话 old']);
  });

  it('只带最后一条 user 与最后一条 assistant，并按时间排序', () => {
    const samples = build(
      [session('s1', 1)],
      {
        s1: [
          message('u1', 's1', 'user', '第一问', 1),
          message('a1', 's1', 'assistant', '第一答', 2),
          message('u2', 's1', 'user', '最后一问', 3),
          message('a2', 's1', 'assistant', '最后一答', 4),
        ],
      },
      null,
    );

    expect(samples[0].messages).toEqual([
      { role: 'user', content: '最后一问' },
      { role: 'assistant', content: '最后一答' },
    ]);
  });

  it('压掉换行并截断过长的标题与消息', () => {
    const samples = build(
      [session('s1', 1, '标题\n带换行' + 'x'.repeat(SUGGESTION_SAMPLE_TITLE_CHARS))],
      { s1: [message('u1', 's1', 'user', '第一行\n第二行  ' + 'y'.repeat(SUGGESTION_SAMPLE_MESSAGE_CHARS), 1)] },
      null,
    );

    const [sample] = samples;
    expect(sample.title.startsWith('标题 带换行')).toBe(true);
    expect(sample.title.length).toBe(SUGGESTION_SAMPLE_TITLE_CHARS);
    expect(sample.messages[0].content.startsWith('第一行 第二行')).toBe(true);
    expect(sample.messages[0].content.length).toBe(SUGGESTION_SAMPLE_MESSAGE_CHARS);
  });

  it('跳过空白消息，但保留只有标题的会话', () => {
    const samples = build(
      [session('s1', 1, '只改过标题'), session('s2', 2, '有消息')],
      {
        s1: [message('u1', 's1', 'user', '   \n ', 1)],
        s2: [message('u2', 's2', 'user', '真实内容', 1)],
      },
      null,
    );

    expect(samples).toEqual([
      { title: '有消息', messages: [{ role: 'user', content: '真实内容' }] },
      { title: '只改过标题', messages: [] },
    ]);
  });

  it('标题为空且没有消息的会话没有信息量，直接丢掉', () => {
    const samples = build([session('s1', 1, '')], { s1: [] }, null);

    expect(samples).toEqual([]);
  });

  it('limit 限制参考的会话段数', () => {
    const sessions = Array.from({ length: 10 }, (_, index) => session(`s${index}`, index));

    const samples = build(sessions, {}, null);

    expect(samples).toHaveLength(6);
    // 最新的在前：s9、s8……
    expect(samples[0].title).toBe('会话 s9');
  });
});
