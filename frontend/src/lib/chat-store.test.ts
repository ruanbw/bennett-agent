import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import { TRANSPORT_INCOMPLETE, type ChatEvent } from '../types'
import { buildLiveMessage } from './chat-message'
import {
  activeSessionIds,
  appendNotice,
  applyEvent,
  clearApproval,
  clearApprovalForMessage,
  clearClarification,
  clearFinishedRun,
  createRun,
  finishRun,
  flushNow,
  getRun,
  getRunVersion,
  getRunningSessionsKey,
  isRunActive,
  isRunPersistFailed,
  markRunPersistFailed,
  removeRun,
  setRunError,
  subscribeRun,
  subscribeRunningSessions,
  type CreateRunParams,
} from './chat-store'

const SESSIONS = ['a', 'b', 'c']
/** store 是模块级单例，用例之间必须清干净 */
const resetStore = () => {
  for (const sessionId of [...SESSIONS, ...activeSessionIds()]) removeRun(sessionId)
  flushNow()
}

beforeEach(resetStore)
afterEach(resetStore)

const start = (sessionId = 'a', overrides: Partial<CreateRunParams> = {}) =>
  createRun({ sessionId, assistantMsgId: `m_${sessionId}`, model: 'openai/gpt-4o', ...overrides })

describe('run 生命周期', () => {
  it('同一会话同时只允许一个运行中的任务', () => {
    expect(start('a')).not.toBeNull()
    expect(start('a')).toBeNull()
    expect(isRunActive('a')).toBe(true)
  })

  it('新轮次开始前清掉同会话里已结束的旧 run', () => {
    start('a')
    applyEvent('a', { type: 'content', delta: '上一轮' })
    finishRun('a', {})

    start('a')

    // 否则新轮次会读到上一轮残留的内容
    expect(getRun('a')!.content).toBe('')
  })

  it('finishRun 结算思考耗时（只有思考没有正文的情况）', () => {
    vi.useFakeTimers()
    try {
      start('a')
      applyEvent('a', { type: 'thinking', delta: '想' })
      vi.advanceTimersByTime(120)

      expect(finishRun('a', {})!.thinkingMs).toBeGreaterThan(0)
    } finally {
      vi.useRealTimers()
    }
  })

  it('结束标记与 stopped 都落到 run 上', () => {
    start('a')
    finishRun('a', { stopped: true })

    expect(getRun('a')!.finished).toBe(true)
    expect(getRun('a')!.stopped).toBe(true)
  })

  it('未收到 done 且非主动停止 → incomplete', () => {
    start('a')
    finishRun('a', {})

    expect(getRun('a')!.incomplete).toBe(true)
  })

  it('主动停止不算 incomplete', () => {
    start('a')
    applyEvent('a', { type: 'done' })
    finishRun('a', { stopped: true })

    expect(getRun('a')!.incomplete).toBe(false)
  })

  it('收到 done 就不算 incomplete', () => {
    start('a')
    applyEvent('a', { type: 'done' })
    finishRun('a', {})

    expect(getRun('a')!.incomplete).toBe(false)
  })

  it('error 是合法终止，不算 incomplete', () => {
    start('a')
    applyEvent('a', { type: 'error', message: '上游炸了' })
    finishRun('a', {})

    // 只认 done 会把正常报错判成「连接中断」：用户先看到错误，又看到一句内容不完整
    expect(getRun('a')!.sawError).toBe(true)
    expect(getRun('a')!.incomplete).toBe(false)
  })

  it('丢过帧（damaged）时即使随后收到 done 也算 incomplete', () => {
    start('a')
    applyEvent('a', { type: TRANSPORT_INCOMPLETE, damaged: true })
    applyEvent('a', { type: 'done' })
    finishRun('a', {})

    expect(getRun('a')!.damaged).toBe(true)
    expect(getRun('a')!.incomplete).toBe(true)
  })

  it('用户主动停止不算 incomplete', () => {
    start('a')
    applyEvent('a', { type: 'error', message: '上游炸了' })
    finishRun('a', { stopped: true })

    expect(getRun('a')!.incomplete).toBe(false)
  })
})

describe('事件折叠', () => {
  it('思考与正文各自累加', () => {
    start('a')
    applyEvent('a', { type: 'thinking', delta: '想了' })
    applyEvent('a', { type: 'thinking', delta: '想' })
    applyEvent('a', { type: 'content', delta: '答' })

    const run = getRun('a')!
    expect(run.thinking).toBe('想了想')
    expect(run.content).toBe('答')
  })

  it('正文一出现就结算思考计时', () => {
    vi.useFakeTimers()
    try {
      start('a')
      applyEvent('a', { type: 'thinking', delta: '想' })
      vi.advanceTimersByTime(50)
      applyEvent('a', { type: 'content', delta: '答' })

      expect(getRun('a')!.thinkingMs).toBeGreaterThan(0)
    } finally {
      vi.useRealTimers()
    }
  })

  it('工具调用先建条目，结果到达时补齐', () => {
    start('a')
    applyEvent('a', { type: 'tool_call', tool_call_id: 'c1', tool_name: 'tavily_search', args: '{"q":1}' })

    expect(getRun('a')!.toolCalls[0]).toMatchObject({
      toolCallId: 'c1',
      toolName: 'tavily_search',
      argsText: '{"q":1}',
      result: undefined,
      status: 'running',
    })
    // 起点在收到 tool_call 的那一刻打上，完成时间此刻还没有
    expect(typeof getRun('a')!.toolCalls[0].startedAt).toBe('number')
    expect(getRun('a')!.toolCalls[0].finishedAt).toBeUndefined()

    applyEvent('a', { type: 'tool_result', tool_call_id: 'c1', tool_name: 'tavily_search', result: 'ok' })

    expect(getRun('a')!.toolCalls[0]).toMatchObject({ result: 'ok', status: 'complete' })
    expect(typeof getRun('a')!.toolCalls[0].finishedAt).toBe('number')
  })

  it('耗时的完成时间只记第一次：同一结果重复到达不会把耗时越拉越长', () => {
    start('a')
    applyEvent('a', { type: 'tool_call', tool_call_id: 'c1', tool_name: 'tavily_search', args: '{}' })
    applyEvent('a', { type: 'tool_result', tool_call_id: 'c1', tool_name: 'tavily_search', result: 'ok' })
    const firstFinish = getRun('a')!.toolCalls[0].finishedAt

    applyEvent('a', { type: 'tool_result', tool_call_id: 'c1', tool_name: 'tavily_search', result: 'ok' })

    expect(getRun('a')!.toolCalls[0].finishedAt).toBe(firstFinish)
  })

  it('结果先于调用到达时也能补上条目', () => {
    start('a')
    applyEvent('a', { type: 'tool_result', tool_call_id: 'c9', tool_name: 't', result: 'r' })

    // 没有起点就没有可算的耗时：只记完成时间不参与展示（chat-message 会跳过它）
    expect(getRun('a')!.toolCalls[0]).toMatchObject({
      toolCallId: 'c9',
      toolName: 't',
      argsText: '',
      result: 'r',
      status: 'complete',
    })
    expect(getRun('a')!.toolCalls[0].finishedAt).toBeUndefined()
  })

  it('失败 outcome 落到工具记录上，成功则不写该字段', () => {
    start('a')
    applyEvent('a', {
      type: 'tool_result',
      tool_call_id: 'c1',
      tool_name: 't',
      result: '工具执行失败',
      outcome: 'failed',
    })
    applyEvent('a', {
      type: 'tool_result',
      tool_call_id: 'c2',
      tool_name: 't',
      result: 'ok',
      outcome: 'success',
    })

    expect(getRun('a')!.toolCalls[0]).toMatchObject({ outcome: 'failed', result: '工具执行失败' })
    expect(getRun('a')!.toolCalls[1].outcome).toBeUndefined()
  })

  it('clarification 事件落成前端形状', () => {
    start('a')
    applyEvent('a', {
      type: 'clarification',
      tool_call_id: 'ask-1',
      question: '选哪个？',
      options: ['A', 'B'],
      allow_custom_input: false,
    })

    expect(getRun('a')!.clarification).toEqual({
      toolCallId: 'ask-1',
      question: '选哪个？',
      options: ['A', 'B'],
      allowCustomInput: false,
    })
  })

  it('fallback 事件记录模型切换，且不写进正文', () => {
    start('a')
    expect(
      applyEvent('a', { type: 'fallback', from_model: 'openai/gpt-4o', to_model: 'openai/gpt-4o-mini' }),
    ).toBe(true)
    applyEvent('a', { type: 'content', delta: '答' })

    const run = getRun('a')!
    expect(run.fallback).toEqual({
      fromModel: 'openai/gpt-4o',
      toModel: 'openai/gpt-4o-mini',
      reason: null,
    })
    // 写进正文会被当成助手历史再次发给模型，也会被复制/导出当成回答的一部分
    expect(run.content).toBe('答')
  })

  it('compaction 事件记录压缩事实，且不写进正文', () => {
    start('a')
    expect(
      applyEvent('a', {
        type: 'compaction',
        strategy: 'summarize',
        digest_kind: 'model',
        dropped_messages: 6,
        truncated_messages: 2,
        used_tokens_before: 120_000,
        used_tokens_after: 30_000,
        limit_tokens: 40_000,
      }),
    ).toBe(true)
    applyEvent('a', { type: 'content', delta: '答' })

    const run = getRun('a')!
    expect(run.compaction).toEqual({
      strategy: 'summarize',
      // 事件带了 digest_kind 就原样落盘：丢失它会让「抽取式兜底」在界面上说成「已折叠成摘要」
      digestKind: 'model',
      droppedMessages: 6,
      truncatedMessages: 2,
      usedTokensBefore: 120_000,
      usedTokensAfter: 30_000,
      limitTokens: 40_000,
    })
    // 与 fallback 同一条约束：这一行是元信息，不属于回答正文
    expect(run.content).toBe('答')
  })

  it('compaction 事件缺少可选字段时补零而不是 undefined', () => {
    // 老服务端可能只给必要字段：落库形状必须稳定，否则前端各处都要判空
    start('a')
    applyEvent('a', {
      type: 'compaction',
      strategy: 'truncate',
      used_tokens_before: 10,
      used_tokens_after: 5,
      limit_tokens: 100,
    })

    expect(getRun('a')!.compaction).toEqual({
      strategy: 'truncate',
      digestKind: null,
      droppedMessages: 0,
      truncatedMessages: 0,
      usedTokensBefore: 10,
      usedTokensAfter: 5,
      limitTokens: 100,
    })
  })

  it('error 事件追加可见提示', () => {
    start('a')
    applyEvent('a', { type: 'error', message: '上游炸了' })

    expect(getRun('a')!.content).toContain('**错误**: 上游炸了')
  })

  it('error 事件记录服务端给出的 retryable，供「重试」按钮判断', () => {
    start('a')
    applyEvent('a', { type: 'error', message: '上游炸了', retryable: true })

    expect(getRun('a')!.error).toEqual({ message: '上游炸了', retryable: true, code: null })
  })

  it('旧服务端不返回 retryable 时按不可重试处理', () => {
    start('a')
    applyEvent('a', { type: 'error', message: '校验失败' })

    expect(getRun('a')!.error).toEqual({ message: '校验失败', retryable: false, code: null })
  })

  it('上下文超限的提示换标签，不和一般故障混为一类', () => {
    start('a')
    // 服务端文案里带用量与动作，前端不再自己拼一遍（重复拼接会两处漂移）
    applyEvent('a', {
      type: 'error',
      message: '本会话上下文约 900,000 tokens，超出上限……请新建会话后继续提问',
      retryable: false,
      code: 'context_overflow',
    })

    expect(getRun('a')!.content).toContain('**上下文已满**:')
    expect(getRun('a')!.content).not.toContain('**错误**:')
    expect(getRun('a')!.error?.code).toBe('context_overflow')
  })

  it('模型不可用的提示换标签，重试按钮也不再给（换模型才有用）', () => {
    start('a')
    applyEvent('a', {
      type: 'error',
      message: '模型已停用或不存在，请刷新模型列表后重试',
      retryable: false,
      code: 'model_unavailable',
    })

    expect(getRun('a')!.content).toContain('**模型不可用**:')
    expect(getRun('a')!.error?.code).toBe('model_unavailable')
  })

  it('服务端内部错误带上分类，方便界面区分「查库失败」与「模型被停用」', () => {
    start('a')
    applyEvent('a', {
      type: 'error',
      message: '请求处理失败，请重试（错误编号 abc123）',
      retryable: true,
      code: 'internal_error',
    })

    expect(getRun('a')!.content).toContain('**服务端错误**:')
    expect(getRun('a')!.error?.code).toBe('internal_error')
  })

  it('未知的 code 不落进 run（不让协议外的字符串影响渲染判断）', () => {
    start('a')
    const run = getRun('a')!
    applyEvent('a', {
      type: 'error',
      message: '出错了',
      // 模拟更新的服务端发了本版前端还认不出的分类
      code: 'something_new' as unknown as undefined,
    })

    expect(run.content).toContain('**错误**:')
    expect(run.error?.code).toBeNull()
  })

  it('usage 事件记录真实用量，且不写进正文', () => {
    start('a')
    expect(
      applyEvent('a', {
        type: 'usage',
        context_tokens: 1066,
        context_window: 1048000,
        context_limit_tokens: 648000,
        output_tokens: 2,
        cache_read_tokens: 896,
      }),
    ).toBe(true)
    applyEvent('a', { type: 'content', delta: '答' })

    const run = getRun('a')!
    expect(run.usage).toEqual({
      contextTokens: 1066,
      contextWindow: 1048000,
      contextLimitTokens: 648000,
      outputTokens: 2,
      cacheReadTokens: 896,
      // 事件里没有计时块 → null（=「没量到」），不是补一个 0 步的空块
      timing: null,
    })
    // 与 fallback 同一条约束：这一行是元信息，不属于回答正文
    expect(run.content).toBe('答')
  })

  it('usage 事件里的计时块被转成 camelCase（线上 snake_case → 本地形状）', () => {
    start('a')
    applyEvent('a', {
      type: 'usage',
      context_tokens: 1066,
      output_tokens: 320,
      cache_read_tokens: 896,
      timing: {
        steps: 3,
        turn_ms: 6800,
        llm_ms: 4200,
        tool_ms: 2400,
        ttft_ms: 520,
        decode_ms: 2000,
        decode_tokens: 400,
      },
    })

    // store 是**唯一**改名的地方：之后所有消费端只见 camelCase，不需要各自兼容两套
    // 命名。漏掉这次改名就是静默返回 null——药丸不出现，而没有任何报错指出原因。
    expect(getRun('a')!.usage?.timing).toEqual({
      steps: 3,
      turnMs: 6800,
      llmMs: 4200,
      toolMs: 2400,
      ttftMs: 520,
      decodeMs: 2000,
      decodeTokens: 400,
    })
  })

  it('计时块里部分字段缺席时，解码相关的成对字段保持 null 而不是 0', () => {
    start('a')
    applyEvent('a', {
      type: 'usage',
      context_tokens: 100,
      output_tokens: 5,
      cache_read_tokens: 0,
      timing: { steps: 1, turn_ms: 1200, llm_ms: 1200, tool_ms: 0 },
    })

    const timing = getRun('a')!.usage?.timing
    expect(timing).not.toBeNull()
    expect(timing!.ttftMs).toBeNull()
    expect(timing!.decodeMs).toBeNull()
    expect(timing!.decodeTokens).toBeNull()
  })

  it('计时块缺席时是 null，而不是补一个 0 步的空块', () => {
    start('a')
    applyEvent('a', { type: 'usage', context_tokens: 100, output_tokens: 1, cache_read_tokens: 0 })

    expect(getRun('a')!.usage?.timing).toBeNull()
  })

  it('用量里的窗口与预算上限缺失时按 null 记，而不是编一个数', () => {
    start('a')
    applyEvent('a', {
      type: 'usage',
      context_tokens: 1066,
      context_window: null,
      context_limit_tokens: null,
      output_tokens: 2,
      cache_read_tokens: 0,
    })

    expect(getRun('a')!.usage?.contextWindow).toBeNull()
    expect(getRun('a')!.usage?.contextLimitTokens).toBeNull()
  })

  it('INCOMPLETE 追加中断提示并标记不完整', () => {
    start('a')
    applyEvent('a', { type: TRANSPORT_INCOMPLETE, damaged: false })

    expect(getRun('a')!.incomplete).toBe(true)
    expect(getRun('a')!.content).toContain('连接已中断')
  })

  it('damaged 的 INCOMPLETE 提示里点明收到无法解析的数据', () => {
    start('a')
    applyEvent('a', { type: TRANSPORT_INCOMPLETE, damaged: true })

    expect(getRun('a')!.content).toContain('无法解析的流数据')
  })

  describe('setRunError', () => {
    it('没有输出时按「本轮失败」收尾，不再叠一条「回复不完整」', () => {
      start('a')
      setRunError('a', {
        message: '网络连接中断，请检查网络后重试',
        retryable: true,
        code: null,
      })

      const run = getRun('a')!
      expect(run.error).toEqual({
        message: '网络连接中断，请检查网络后重试',
        retryable: true,
        code: null,
      })
      expect(run.content).toContain('网络连接中断')
      expect(run.sawError).toBe(true)

      finishRun('a', {})
      expect(run.incomplete).toBe(false)
    })

    it('已经流出半截内容时保持 incomplete，让用户知道看到的回答不全', () => {
      start('a')
      applyEvent('a', { type: 'content', delta: '半截回答' })
      setRunError('a', { message: '请求超时，请重试', retryable: true, code: null })

      const run = getRun('a')!
      expect(run.error?.retryable).toBe(true)
      expect(run.sawError).toBe(false)

      finishRun('a', {})
      expect(run.incomplete).toBe(true)
    })

    it('会话不存在时是空操作（落库回读/竞态下可能已经没有 run）', () => {
      expect(() => setRunError('missing', { message: 'x', retryable: true, code: null })).not.toThrow()
    })
  })

  it('未知事件被忽略且不触发渲染', () => {
    start('a')
    flushNow()
    const listener = vi.fn()
    subscribeRun('a', listener)
    // 模拟服务端未来新增的事件类型：客户端契约里没有它
    expect(applyEvent('a', { type: '未来新事件' } as unknown as ChatEvent)).toBe(false)
    flushNow()

    expect(listener).not.toHaveBeenCalled()
  })

  it('done 不触发渲染（只是内部标记）', () => {
    start('a')
    flushNow()
    const listener = vi.fn()
    subscribeRun('a', listener)

    expect(applyEvent('a', { type: 'done' })).toBe(false)
    flushNow()

    expect(listener).not.toHaveBeenCalled()
  })

  it('没有 run 时折叠事件是空操作', () => {
    expect(applyEvent('nope', { type: 'content', delta: 'x' })).toBe(false)
  })
})

describe('partOrder（内容块到达顺序）', () => {
  it('按事件到达顺序记录：思考 → 工具 → 正文', () => {
    start('a')
    applyEvent('a', { type: 'thinking', delta: '想了' })
    applyEvent('a', { type: 'tool_call', tool_call_id: 'c1', tool_name: 'tavily_search', args: '{}' })
    applyEvent('a', { type: 'content', delta: '答' })

    expect(getRun('a')!.partOrder).toEqual(['reasoning', 'tool-call', 'text'])
  })

  it('同一类块的后续增量不重复占位', () => {
    start('a')
    applyEvent('a', { type: 'thinking', delta: '想' })
    applyEvent('a', { type: 'thinking', delta: '了' })
    applyEvent('a', { type: 'content', delta: '答' })
    applyEvent('a', { type: 'content', delta: '案' })

    expect(getRun('a')!.partOrder).toEqual(['reasoning', 'text'])
  })

  it('每个新工具调用各占一位：同名不同 id 不合并', () => {
    start('a')
    applyEvent('a', { type: 'tool_call', tool_call_id: 'c1', tool_name: 'tavily_search', args: '{}' })
    applyEvent('a', { type: 'tool_call', tool_call_id: 'c2', tool_name: 'tavily_search', args: '{}' })

    // 两个块：只占一位会让第二个调用被补到末尾，画错与正文的先后关系
    expect(getRun('a')!.partOrder).toEqual(['tool-call', 'tool-call'])
  })

  it('同一 id 的 tool_call 重发不重复占位', () => {
    start('a')
    applyEvent('a', { type: 'tool_call', tool_call_id: 'c1', tool_name: 't', args: '{}' })
    applyEvent('a', { type: 'tool_call', tool_call_id: 'c1', tool_name: 't', args: '{}' })

    expect(getRun('a')!.partOrder).toEqual(['tool-call'])
  })

  it('空增量不占位（没有内容的块不该出现在顺序表里）', () => {
    start('a')
    applyEvent('a', { type: 'thinking', delta: '' })
    applyEvent('a', { type: 'content', delta: '' })

    expect(getRun('a')!.partOrder).toEqual([])
  })

  it('与 chat-message 对接：工具按到达顺序排，正文整块排在最后', () => {
    start('a')
    applyEvent('a', { type: 'tool_call', tool_call_id: 'c1', tool_name: 't', args: '{}' })
    applyEvent('a', { type: 'content', delta: '中间的话' })
    applyEvent('a', { type: 'tool_call', tool_call_id: 'c2', tool_name: 't', args: '{}' })

    const parts = buildLiveMessage(getRun('a')!).content as unknown as Array<{ type: string }>

    // 顺序表记的是「第一个正文增量」的位置；渲染时正文整块钉在最后，
    // 否则「先吐半句开场白再调工具」会把最终答案顶到过程组上面（见 buildParts 注释）
    expect(parts.map((part) => part.type)).toEqual(['tool-call', 'tool-call', 'text'])
    expect(getRun('a')!.partOrder).toEqual(['tool-call', 'text', 'tool-call'])
  })
})

describe('appendNotice', () => {
  it('带 detail 时格式为 label: detail', () => {
    start('a')
    appendNotice('a', '请求失败', 'HTTP 500')

    expect(getRun('a')!.content).toBe('\n\n> ⚠️ **请求失败**: HTTP 500')
  })

  it('不带 detail 时只有 label', () => {
    start('a')
    appendNotice('a', '连接已中断')

    expect(getRun('a')!.content).toBe('\n\n> ⚠️ **连接已中断**')
  })
})

describe('订阅粒度（O-1）', () => {
  it('会话 A 的订阅者不会因会话 B 的增量而触发', () => {
    start('a')
    start('b')
    flushNow()

    const listenerA = vi.fn()
    subscribeRun('a', listenerA)

    applyEvent('b', { type: 'content', delta: 'x' })
    flushNow()

    expect(listenerA).not.toHaveBeenCalled()
  })

  it('自己的增量会触发自己的订阅者', () => {
    start('a')
    flushNow()

    const listenerA = vi.fn()
    subscribeRun('a', listenerA)

    applyEvent('a', { type: 'content', delta: 'x' })
    flushNow()

    expect(listenerA).toHaveBeenCalledTimes(1)
  })

  it('一次网络分片里的多个增量合并成一次渲染', () => {
    start('a')
    flushNow()

    const listener = vi.fn()
    subscribeRun('a', listener)

    applyEvent('a', { type: 'content', delta: '1' })
    applyEvent('a', { type: 'content', delta: '2' })
    applyEvent('a', { type: 'content', delta: '3' })
    flushNow()

    expect(listener).toHaveBeenCalledTimes(1)
  })

  it('退订后不再收到通知', () => {
    start('a')
    flushNow()

    const listener = vi.fn()
    const unsubscribe = subscribeRun('a', listener)
    unsubscribe()

    applyEvent('a', { type: 'content', delta: 'x' })
    flushNow()

    expect(listener).not.toHaveBeenCalled()
  })

  it('getRunVersion 按会话独立递增', () => {
    start('a')
    start('b')
    flushNow()
    const beforeA = getRunVersion('a')
    const beforeB = getRunVersion('b')

    applyEvent('a', { type: 'content', delta: 'x' })
    flushNow()

    // 版本号来自全局单调计数器（不回退），因此只断言「自己变大、别人不动」
    expect(getRunVersion('a')).toBeGreaterThan(beforeA)
    expect(getRunVersion('b')).toBe(beforeB)
  })

  it('run 被移除后版本号继续递增（同值不会触发重渲染）', () => {
    start('a')
    flushNow()
    const before = getRunVersion('a')
    expect(before).toBeGreaterThan(0)

    removeRun('a')
    flushNow()
    const afterRemove = getRunVersion('a')
    // 旧实现删掉版本记录后从 1 重新开始：快照没变 → useSyncExternalStore 不重渲染，
    // 界面会停在已经被删除的 run 上
    expect(afterRemove).toBeGreaterThan(before)

    start('a')
    flushNow()
    expect(getRunVersion('a')).toBeGreaterThan(afterRemove)
  })

  it('未订阅的通知不会打扰 running-sessions 订阅者（流式增量不算集合变化）', () => {
    start('a')
    flushNow()

    const listener = vi.fn()
    subscribeRunningSessions(listener)

    applyEvent('a', { type: 'content', delta: 'x' })
    flushNow()

    expect(listener).not.toHaveBeenCalled()
  })

  it('running-sessions 订阅者只在集合真正变化时触发', () => {
    const listener = vi.fn()
    subscribeRunningSessions(listener)

    start('a')
    flushNow()
    expect(listener).toHaveBeenCalledTimes(1)
    expect(getRunningSessionsKey()).toBe('a')

    finishRun('a', {})
    flushNow()
    expect(listener).toHaveBeenCalledTimes(2)
    expect(getRunningSessionsKey()).toBe('')

    // 空集合上再做无效变更，不该再通知
    applyEvent('a', { type: 'content', delta: 'x' })
    flushNow()
    expect(listener).toHaveBeenCalledTimes(2)
  })

  it('running-sessions 快照是排序稳定的字符串', () => {
    start('a')
    start('b')
    flushNow()

    expect(getRunningSessionsKey()).toBe('a,b')

    finishRun('a', {})
    flushNow()

    expect(getRunningSessionsKey()).toBe('b')
  })
})

describe('清理', () => {
  it('已结束且无待答提问 → 可以丢弃内存态', () => {
    start('a')
    finishRun('a', {})
    clearFinishedRun('a')
    flushNow()

    expect(getRun('a')).toBeNull()
  })

  it('仍有待答提问时保留内存态（否则浮层失去依托）', () => {
    start('a')
    // allow_custom_input 是线上契约的必填字段；缺省时 applyEvent 同样按 true 处理
    applyEvent('a', { type: 'clarification', tool_call_id: 'c', question: '选？', options: [], allow_custom_input: true })
    finishRun('a', {})

    clearFinishedRun('a')
    flushNow()

    expect(getRun('a')).not.toBeNull()
  })

  it('忽略提问后内存态才真正释放', () => {
    start('a')
    applyEvent('a', { type: 'clarification', tool_call_id: 'c', question: '选？', options: [], allow_custom_input: true })
    finishRun('a', {})

    clearClarification('a')
    clearFinishedRun('a')
    flushNow()

    expect(getRun('a')).toBeNull()
  })

  it('生成中的 run 不会被丢弃', () => {
    start('a')
    clearFinishedRun('a')
    flushNow()

    expect(isRunActive('a')).toBe(true)
  })
})

describe('落库失败（persistFailed）', () => {
  it('标记后 clearFinishedRun 不再丢弃内存态', () => {
    start('a')
    applyEvent('a', { type: 'content', delta: '刚流出的回复' })
    applyEvent('a', { type: 'done' })
    markRunPersistFailed('a')
    finishRun('a', {})

    clearFinishedRun('a')
    flushNow()

    // DB 里还是旧内容：丢掉内存态等于用旧内容替换刚流出的回复
    expect(getRun('a')!.content).toBe('刚流出的回复')
    expect(isRunPersistFailed('a')).toBe(true)
  })

  it('重复标记只返回一次 true（调用方据此只报错一次）', () => {
    start('a')

    expect(markRunPersistFailed('a')).toBe(true)
    expect(markRunPersistFailed('a')).toBe(false)
  })

  it('没有 run 时标记与查询都是空操作', () => {
    expect(markRunPersistFailed('nope')).toBe(false)
    expect(isRunPersistFailed('nope')).toBe(false)
  })
})

describe('失败提示不叠两层「请求失败」', () => {
  it('消息自带前缀时，引用块只保留一个', () => {
    start('a')
    setRunError('a', { message: '请求失败：接口返回的不是事件流', retryable: true, code: null })

    const content = getRun('a')!.content
    expect(content).toContain('**请求失败**: 接口返回的不是事件流')
    expect(content.match(/请求失败/g)).toHaveLength(1)
    // 结构化字段保留原文：重试/分类判断不该被展示层的处理影响
    expect(getRun('a')!.error?.message).toBe('请求失败：接口返回的不是事件流')
  })

  it('没有前缀的文案原样保留', () => {
    start('a')
    setRunError('a', { message: '网络连接中断，请检查网络后重试', retryable: true, code: null })

    expect(getRun('a')!.content).toContain('**请求失败**: 网络连接中断')
  })
})

describe('停止时收尾仍在进行的工具调用', () => {
  const toolEvent = (id: string) =>
    ({ type: 'tool_call', tool_call_id: id, tool_name: 'get_current_time', args: '{}' }) as const

  it('点停止后不会永远停在「进行中」', () => {
    start('a')
    applyEvent('a', toolEvent('t1'))

    const run = finishRun('a', { stopped: true })!

    expect(run.toolCalls[0]).toMatchObject({ toolCallId: 't1', status: 'complete' })
    // 不补结果：没有结果可以佐证「成功」，渲染层据此显示「未完成，工具没有返回结果」
    expect(run.toolCalls[0].result).toBeUndefined()
  })

  it('已经拿到结果的调用不受影响', () => {
    start('a')
    applyEvent('a', toolEvent('t1'))
    applyEvent('a', {
      type: 'tool_result',
      tool_call_id: 't1',
      tool_name: 'get_current_time',
      result: '16:00',
      outcome: 'success',
    })

    const run = finishRun('a', {})!

    expect(run.toolCalls[0]).toMatchObject({ status: 'complete', result: '16:00' })
  })

  it('没有结果时界面按「未完成」而不是「进行中」展示（不是假装成功）', async () => {
    const { resolveToolCallViewStatus } = await import('./tool-call-view')
    start('a')
    applyEvent('a', toolEvent('t1'))
    finishRun('a', { stopped: true })

    // buildParts 不传 status：没有结果即「停在半途」，与 memory 里的 complete 不矛盾
    expect(resolveToolCallViewStatus(undefined, undefined)).toBe('interrupted')
  })})

describe('备用模型切换事件', () => {
  const fallbackEvent = (reason?: string) =>
    ({
      type: 'fallback',
      from_model: 'gw/primary',
      to_model: 'gw/backup',
      ...(reason === undefined ? {} : { reason }),
    }) as const;

  it('记下切换原因，供提示行与导出使用', () => {
    start('a')
    applyEvent('a', fallbackEvent('上游限流'))

    expect(getRun('a')!.fallback).toEqual({
      fromModel: 'gw/primary',
      toModel: 'gw/backup',
      reason: '上游限流',
    })
  })

  it('老服务端不带 reason 时记成 null，而不是空串或「未知」', () => {
    start('a')
    applyEvent('a', fallbackEvent())

    expect(getRun('a')!.fallback?.reason).toBeNull()
  })
})

/**
 * M3：点「忽略」之后审批卡片必须消失。
 *
 * 老实现的病根在 `clearFinishedRun`：它只对 clarification 保留内存态，审批轮的内存
 * run 在回读后就被丢掉了。而 `ChatProvider` 的 `dbMessages` 是一份 useState 快照
 * （不是 live query），「忽略」只改 IndexedDB 的话屏幕上的列表不会更新——卡片留在
 * 原处、再点也没用。
 */
describe('审批卡片的忽略（M3）', () => {
  const approvalEvent: ChatEvent = {
    type: 'approval_required',
    tool_calls: [
      {
        tool_call_id: 't1',
        tool_name: 'delete_file',
        args: '{"path":"a.txt"}',
        description: '删除 a.txt',
        risk_level: 'dangerous',
      },
    ],
  }

  it('有待审批调用时保留内存态（否则卡片失去依托）', () => {
    start('a')
    applyEvent('a', approvalEvent)
    finishRun('a', {})

    clearFinishedRun('a')
    flushNow()

    expect(getRun('a')).not.toBeNull()
    expect(getRun('a')!.approval!.toolCalls).toHaveLength(1)
  })

  it('忽略之后内存态才真正释放（与澄清完全对称）', () => {
    start('a')
    applyEvent('a', approvalEvent)
    finishRun('a', {})

    clearApproval('a')
    clearFinishedRun('a')
    flushNow()

    expect(getRun('a')).toBeNull()
  })

  it('clearApproval 清掉标记并通知订阅者（覆盖层据此重渲染）', () => {
    start('a')
    applyEvent('a', approvalEvent)
    finishRun('a', {})
    flushNow()

    const listener = vi.fn()
    subscribeRun('a', listener)

    clearApproval('a')
    flushNow()

    expect(getRun('a')!.approval).toBeNull()
    // 不通知就不会重渲染：卡片会一直停在屏幕上
    expect(listener).toHaveBeenCalledTimes(1)
  })

  it('clearApproval 对没有审批的 run 是空操作（不触发无谓重渲染）', () => {
    start('a')
    finishRun('a', {})
    flushNow()

    const listener = vi.fn()
    subscribeRun('a', listener)

    clearApproval('a')
    flushNow()

    expect(listener).not.toHaveBeenCalled()
  })

  it('clearApprovalForMessage 按消息 id 找回会话（调用点手里只有 messageId）', () => {
    start('a', { assistantMsgId: 'msg_a' })
    applyEvent('a', approvalEvent)
    finishRun('a', {})

    expect(clearApprovalForMessage('msg_a')).toBe(true)
    expect(getRun('a')!.approval).toBeNull()
  })

  it('clearApprovalForMessage 找不到对应消息时返回 false（刷新后内存态已丢弃）', () => {
    expect(clearApprovalForMessage('msg_unknown')).toBe(false)
    expect(clearApprovalForMessage('')).toBe(false)
  })
})

describe('提示的写入形状（一段提示 = 一行，剥离端才剥得掉）', () => {
  it('appendNotice 把 detail 里的换行折成单行', () => {
    start('a')
    appendNotice('a', '请求失败', '连接被重置\n第二行说明')

    // 放过换行的话这一整段在剥离端正则下匹配不到，模型会把多行告警当成自己说过的话
    expect(getRun('a')!.content).toBe('\n\n> ⚠️ **请求失败**: 连接被重置 第二行说明')
  })

  it('setRunError 的详情同样折成单行', () => {
    start('a')
    setRunError('a', {
      message: '请求失败：接口返回的不是事件流\n多次重试仍失败',
      retryable: true,
      code: null,
    })

    const content = getRun('a')!.content
    expect(content).toBe('\n\n> ⚠️ **请求失败**: 接口返回的不是事件流 多次重试仍失败')
    expect(content).not.toContain('\n第二行')
  })
})
