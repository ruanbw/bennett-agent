import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import type { ChatEvent, MessageRecord } from '../types'
import { abortRun, activeSessionIds, clearFinishedRun, flushNow, getRun, removeRun } from './chat-store'
import {
  flushAllRunsNow,
  registerLifecycleFlush,
  requestSessionMessagesReload,
  resumePersistedServerRun,
  startChatRun,
  stopChatRun,
} from './chat-runs'

/**
 * chat-runs 的两块依赖都在这里替换掉：
 *   - db：IndexedDB 在 node 环境不存在，saveProgress/saveFinal 直接断言调用形状；
 *   - chat-transport：用可控的事件流驱动 run 状态机，不碰 fetch/SSE。
 */
const mocks = vi.hoisted(() => ({
  update: vi.fn(async (_id: string, _changes: Record<string, unknown>) => 1),
  sessionUpdate: vi.fn(async (_id: string, _changes: Record<string, unknown>) => 1),
  streamChat: vi.fn(),
  streamRunEvents: vi.fn(),
  fetchChatRunSnapshot: vi.fn(),
  cancelChatRun: vi.fn(),
  /** loadSessionMessages 读回的记录（真实实现按 seq 优先、createdAt 兜底排序）。 */
  records: [] as MessageRecord[],
  /** `db.messages.get`：审批续跑清空前的快照来源。 */
  record: null as MessageRecord | null,
  get: vi.fn(async () => null as MessageRecord | null),
}))

vi.mock('../db', () => ({
  db: {
    messages: {
      update: mocks.update,
      get: mocks.get,
      // `toArray` 是 loadSessionMessages 的真实调用（内存排序前先全量取出）；
      // `sortBy` 留着是因为同文件里还有按索引导出的老用例写法。
      where: vi.fn(() => ({
        equals: vi.fn(() => ({
          toArray: async () => mocks.records,
          sortBy: async () => mocks.records,
        })),
      })),
    },
    sessions: { update: mocks.sessionUpdate },
  },
}))

vi.mock('./chat-transport', () => ({
  streamChat: mocks.streamChat,
  streamRunEvents: mocks.streamRunEvents,
  fetchChatRunSnapshot: mocks.fetchChatRunSnapshot,
  cancelChatRun: mocks.cancelChatRun,
}))

/** 吐完预设事件后一直挂着：模拟「仍在生成」。 */
function pendingStream(...events: ChatEvent[]): void {
  const gate = new Promise<void>(() => {})
  mocks.streamChat.mockImplementation(async function* () {
    for (const event of events) yield event
    await gate
  })
}

/** 吐完预设事件就结束：配合 done 事件模拟「干净完成」。 */
function finishingStream(...events: ChatEvent[]): void {
  mocks.streamChat.mockImplementation(async function* () {
    for (const event of events) yield event
  })
}

const start = (): void => {
  startChatRun({ sessionId: 'a', assistantMsgId: 'm_a', model: null, reasoningEffort: null })
}

beforeEach(() => {
  mocks.update.mockReset().mockResolvedValue(1)
  mocks.sessionUpdate.mockReset().mockResolvedValue(1)
  mocks.streamChat.mockReset()
  mocks.streamRunEvents.mockReset()
  mocks.fetchChatRunSnapshot.mockReset().mockResolvedValue(null)
  mocks.cancelChatRun.mockReset().mockResolvedValue(null)
  mocks.records.length = 0
  mocks.record = null
  mocks.get.mockReset().mockImplementation(async () => mocks.record)
  // 默认按「浏览器没有 Web Locks」跑：这些用例都是单标签页场景，等价于改动前的行为。
  // 真实锁管理器还会在用例之间留下没释放的锁（挂起的 pendingStream 不会被中止），
  // 下一个用例的同名会话就直接拿不到锁了。
  vi.stubGlobal('navigator', {})
})

afterEach(async () => {
  for (const sessionId of ['a', ...activeSessionIds()]) removeRun(sessionId)
  flushNow()
  // toast 是模块级状态 + 自动消失定时器：不清会漏到下一条用例
  const { dismissAllToasts } = await import('./toast')
  dismissAllToasts()
  vi.unstubAllGlobals()
  vi.restoreAllMocks()
})

describe('flushAllRunsNow', () => {
  it('把进行中 run 的最新内容立刻落库（不等节流窗口）', async () => {
    pendingStream({ type: 'content', delta: 'A' }, { type: 'content', delta: 'B' })

    start()
    await vi.waitFor(() => expect(getRun('a')?.content).toBe('AB'))

    mocks.update.mockClear()
    flushAllRunsNow()

    expect(mocks.update).toHaveBeenCalledTimes(1)
    expect(mocks.update).toHaveBeenCalledWith(
      'm_a',
      expect.objectContaining({ content: 'AB', incomplete: true }),
    )
  })

  it('已结束的 run 不再补写（终态由 saveFinal 负责）', async () => {
    finishingStream({ type: 'content', delta: '答完' }, { type: 'done' })

    start()
    await vi.waitFor(() => expect(getRun('a')?.finished).toBe(true))

    mocks.update.mockClear()
    flushAllRunsNow()

    expect(mocks.update).not.toHaveBeenCalled()
  })
})

describe('关页/切后台补写', () => {
  it('pagehide 与 visibilitychange(hidden) 时立即落库', async () => {
    const listeners = new Map<string, () => void>()
    const fakeWindow = {
      addEventListener: vi.fn((type: string, listener: () => void) => listeners.set(type, listener)),
      removeEventListener: vi.fn(),
    }
    const fakeDocument = {
      addEventListener: vi.fn((type: string, listener: () => void) =>
        listeners.set(`doc:${type}`, listener),
      ),
      removeEventListener: vi.fn(),
      visibilityState: 'hidden',
    }
    vi.stubGlobal('window', fakeWindow)
    vi.stubGlobal('document', fakeDocument)

    const unbind = registerLifecycleFlush()
    try {
      pendingStream({ type: 'content', delta: '最后一句' })
      start()
      await vi.waitFor(() => expect(getRun('a')?.content).toBe('最后一句'))

      mocks.update.mockClear()
      listeners.get('pagehide')!()
      expect(mocks.update).toHaveBeenCalledWith(
        'm_a',
        expect.objectContaining({ content: '最后一句' }),
      )

      mocks.update.mockClear()
      listeners.get('doc:visibilitychange')!()
      expect(mocks.update).toHaveBeenCalledTimes(1)

      // 页面可见时不做无谓写入
      mocks.update.mockClear()
      fakeDocument.visibilityState = 'visible'
      listeners.get('doc:visibilitychange')!()
      expect(mocks.update).not.toHaveBeenCalled()
    } finally {
      unbind()
    }
  })

  it('node 环境（没有 window/document）注册是空操作', () => {
    // 模块加载时已经调用过一次；这里只是确认它不会抛，也不留监听
    expect(typeof window).toBe('undefined')
    expect(() => registerLifecycleFlush()).not.toThrow()
  })
})

describe('落库失败', () => {
  it('终态落库失败时保留内存态、只报错一次', async () => {
    const errorSpy = vi.spyOn(console, 'error').mockImplementation(() => {})
    vi.spyOn(console, 'warn').mockImplementation(() => {})
    mocks.update.mockRejectedValue(new Error('QuotaExceededError'))

    finishingStream({ type: 'content', delta: '刚流出的回复' }, { type: 'done' })

    start()
    await vi.waitFor(() => expect(getRun('a')?.finished).toBe(true))

    expect(getRun('a')!.persistFailed).toBe(true)
    expect(errorSpy).toHaveBeenCalledTimes(1)
    expect(String(errorSpy.mock.calls[0][0])).toContain('落库失败')

    // ChatProvider 读回的旧 DB 内容不能盖掉内存态：clearFinishedRun 必须放行不了
    clearFinishedRun('a')
    expect(getRun('a')!.content).toBe('刚流出的回复')
  })

  it('落库成功时结束的 run 照旧可以被丢弃', async () => {
    finishingStream({ type: 'content', delta: '答完' }, { type: 'done' })

    start()
    await vi.waitFor(() => expect(getRun('a')?.finished).toBe(true))

    clearFinishedRun('a')

    expect(getRun('a')).toBeNull()
  })
})

describe('中止', () => {
  it('用户中止时 stopped 一并落库', async () => {
    mocks.streamChat.mockImplementation(async function* (params: { signal: AbortSignal }) {
      await new Promise((_resolve, reject) => {
        const fail = (): void =>
          reject(Object.assign(new Error('已中止'), { name: 'AbortError' }))
        if (params.signal.aborted) fail()
        else params.signal.addEventListener('abort', fail, { once: true })
      })
      yield { type: 'done' } as const
    })

    start()
    await vi.waitFor(() => expect(mocks.streamChat).toHaveBeenCalled())

    abortRun('a')
    await vi.waitFor(() => expect(getRun('a')?.finished).toBe(true))

    expect(getRun('a')!.stopped).toBe(true)
    expect(getRun('a')!.incomplete).toBe(false)
    expect(mocks.update.mock.calls.at(-1)?.[1]).toEqual(
      expect.objectContaining({ stopped: true, incomplete: false }),
    )
  })

  it('中止时仍在跑的工具调用以 complete 落库（导出不会再写「进行中」）', async () => {
    mocks.streamChat.mockImplementation(async function* (params: { signal: AbortSignal }) {
      yield {
        type: 'tool_call',
        tool_call_id: 't1',
        tool_name: 'get_current_time',
        args: '{}',
      } as const
      await new Promise((_resolve, reject) => {
        const fail = (): void =>
          reject(Object.assign(new Error('已中止'), { name: 'AbortError' }))
        if (params.signal.aborted) fail()
        else params.signal.addEventListener('abort', fail, { once: true })
      })
    })

    start()
    await vi.waitFor(() => expect(getRun('a')?.toolCalls).toHaveLength(1))

    abortRun('a')
    await vi.waitFor(() => expect(getRun('a')?.finished).toBe(true))

    // 终态落库写的是 run.toolCalls 原样：结算必须发生在 saveFinal 之前，否则库里
    // 永久留着一条「进行中」，导出文件也跟着写错
    const final = mocks.update.mock.calls.at(-1)?.[1] as {
      stopped: boolean
      toolCalls: Array<{ status: string }>
    }
    expect(final.stopped).toBe(true)
    expect(final.toolCalls[0]?.status).toBe('complete')
  })
})

/**
 * 可控的锁管理器：语义与 Web Locks 的 `ifAvailable` 一致——拿不到锁时回调照旧被调用、
 * 参数为 null；拿到则持锁到回调返回的 promise 结算。
 */
function fakeLocks(heldNames: string[] = []) {
  const held = new Set(heldNames)
  const request = vi.fn(
    async (name: string, _options: unknown, callback: (lock: unknown) => unknown) => {
      if (held.has(name)) return callback(null)

      held.add(name)
      try {
        return await callback({ name })
      } finally {
        held.delete(name)
      }
    },
  )
  return { held, request }
}

describe('跨标签互斥', () => {
  beforeEach(() => {
    vi.spyOn(console, 'warn').mockImplementation(() => {})
  })

  it('锁被另一个标签页占着时：立即以错误收尾，不发请求，并把提示落库', async () => {
    const locks = fakeLocks(['bennett:chat-run:a'])
    vi.stubGlobal('navigator', { locks })

    start()
    await vi.waitFor(() => expect(getRun('a')?.finished).toBe(true))

    expect(mocks.streamChat).not.toHaveBeenCalled()
    // 提示必须落库：只写内存的话，finished-run 回读后会留下「无解释的空白占位」。
    // 不写流式进度、也不 bump 会话时间戳（内容归持锁那一页）。
    expect(mocks.update).toHaveBeenCalledTimes(1)
    const payload = mocks.update.mock.calls[0][1] as { content: string; stopped: boolean }
    expect(payload.content).toContain('另一个标签页正在生成回复，本次未发送')
    expect(payload.stopped).toBe(true)
    expect(mocks.sessionUpdate).not.toHaveBeenCalled()

    const run = getRun('a')!
    expect(run.content).toContain('另一个标签页正在生成回复，本次未发送')
    expect(run.stopped).toBe(true)
    expect(run.incomplete).toBe(false)
  })

  it('拿到锁时照常生成，并在 run 结束后释放锁', async () => {
    const locks = fakeLocks()
    vi.stubGlobal('navigator', { locks })
    finishingStream({ type: 'content', delta: '答完' }, { type: 'done' })

    start()
    await vi.waitFor(() => expect(getRun('a')?.finished).toBe(true))

    expect(locks.request).toHaveBeenCalledWith(
      'bennett:chat-run:a',
      { ifAvailable: true },
      expect.any(Function),
    )
    expect(getRun('a')!.content).toBe('答完')
    expect(mocks.update).toHaveBeenCalled()
    // 终态落库之后才释放：锁不会漏在一个已经结束的 run 手里
    await vi.waitFor(() => expect(locks.held.size).toBe(0))
  })

  it('锁不可用（旧浏览器）时不互斥，行为与改动前一致', async () => {
    vi.stubGlobal('navigator', {})
    finishingStream({ type: 'content', delta: '答完' }, { type: 'done' })

    start()
    await vi.waitFor(() => expect(getRun('a')?.finished).toBe(true))

    expect(mocks.streamChat).toHaveBeenCalledTimes(1)
    expect(getRun('a')!.content).toBe('答完')
  })
})

describe('跨标签失效后的消息重读', () => {
  const record = (
    overrides: Partial<MessageRecord> & Pick<MessageRecord, 'id' | 'role'>,
  ): MessageRecord => ({ sessionId: 'a', content: '', createdAt: 1, ...overrides })

  it('造一个终态 run 让 UI 回读，内容与库里一致，且不落库', async () => {
    mocks.records.push(
      record({
        id: 'm_a',
        role: 'assistant',
        content: '另一个标签页写的内容',
        thinking: '想过了',
        thinkingMs: 12,
        partOrder: ['reasoning', 'text'],
        incomplete: true,
        approval: { toolCalls: [], token: 'tok' },
        error: { message: '上一次失败', retryable: true, code: null },
        model: 'openai/gpt-4o',
      }),
    )

    await requestSessionMessagesReload('a')

    const run = getRun('a')!
    // ChatProvider 只认「本会话有一个已结束的 run」，据此回读整表并丢弃内存态
    expect(run.finished).toBe(true)
    expect(run.assistantMsgId).toBe('m_a')
    // 覆盖层按库里那条记录摆好，回读落地前不会闪出空白气泡
    expect(run.content).toBe('另一个标签页写的内容')
    expect(run.thinking).toBe('想过了')
    expect(run.thinkingMs).toBe(12)
    expect(run.partOrder).toEqual(['reasoning', 'text'])
    // 审批卡与「重试」按钮也必须随覆盖层还原，否则另一台设备一改就闪断
    expect(run.approval).toEqual({ toolCalls: [], token: 'tok' })
    expect(run.error?.message).toBe('上一次失败')
    expect(run.model).toBe('openai/gpt-4o')
    // 不完整标记按库里的取值走，不能因为「没收全」被算成半截
    expect(run.incomplete).toBe(true)
    expect(run.stopped).toBe(false)
    // 这个 run 只活在内存里
    expect(mocks.update).not.toHaveBeenCalled()
    expect(mocks.sessionUpdate).not.toHaveBeenCalled()
  })

  it('库里还没有助手消息时不造 run', async () => {
    mocks.records.push(record({ id: 'u1', role: 'user', content: '提问' }))

    await requestSessionMessagesReload('a')

    expect(getRun('a')).toBeNull()
  })

  it('本页已有 run 内存态时跳过，不顶掉内存里的内容', async () => {
    mocks.records.push(record({ id: 'm_a', role: 'assistant', content: '库里的旧内容' }))
    pendingStream({ type: 'content', delta: '本页刚流出的' })

    start()
    await vi.waitFor(() => expect(getRun('a')?.content).toBe('本页刚流出的'))

    await requestSessionMessagesReload('a')

    expect(getRun('a')!.content).toBe('本页刚流出的')
    expect(getRun('a')!.finished).toBe(false)
  })

  it('忽略审批后，已结束的 run 可以被丢弃，重读通道不再被永久短路', async () => {
    const { dismissApproval } = await import('./chat-runs')
    const approvalEvent: ChatEvent = {
      type: 'approval_required',
      tool_calls: [
        {
          tool_call_id: 't1',
          tool_name: 'delete_file',
          args: '{}',
          description: '删除文件',
          risk_level: 'dangerous',
        },
      ],
    }
    finishingStream(approvalEvent)
    start()
    await vi.waitFor(() => expect(getRun('a')?.finished).toBe(true))

    // 回读已经完成，但审批还没处理：clearFinishedRun 按设计保留内存态
    clearFinishedRun('a')
    expect(getRun('a')).not.toBeNull()

    // 另一个标签页写了新内容：本页此时还被这个 run 短路
    mocks.records.push(record({ id: 'm_a', role: 'assistant', content: '别的标签页写的' }))
    await requestSessionMessagesReload('a')
    expect(getRun('a')!.content).toBe('')

    // 用户点「忽略」：ChatProvider 的回读 effect 随后会再调一次 clearFinishedRun
    dismissApproval('m_a')
    clearFinishedRun('a')
    expect(getRun('a')).toBeNull()

    // 通道恢复：重读造出的终态 run 覆盖层是库里的新内容
    await requestSessionMessagesReload('a')
    expect(getRun('a')!.finished).toBe(true)
    expect(getRun('a')!.content).toBe('别的标签页写的')
  })
})

describe('429 的 Retry-After 落到错误上', () => {
  it('把「等到什么时候」记成绝对时刻，供按钮倒计时', async () => {
    const { ChatRequestError } = await import('./chat-request-error')
    // 先吐一个空增量（不产生任何可见内容），再抛错：既能走「请求失败」这条路，
    // 也让这个 async generator 真的产出过东西
    mocks.streamChat.mockImplementation(async function* () {
      yield { type: 'content', delta: '' } as const
      throw new ChatRequestError(429, '请求过于频繁，请 17 秒后重试', 17)
    })

    const before = Date.now()
    start()
    await vi.waitFor(() => expect(getRun('a')?.finished).toBe(true))

    const error = getRun('a')?.error
    expect(error?.retryable).toBe(true)
    expect(error?.retryAfterAt).toBeGreaterThanOrEqual(before + 17_000)
    expect(error?.retryAfterAt).toBeLessThanOrEqual(Date.now() + 17_000)
  })

  it('没有 Retry-After 的失败不带冷却', async () => {
    mocks.streamChat.mockImplementation(async function* () {
      yield { type: 'content', delta: '' } as const
      throw new Error('Failed to fetch')
    })

    start()
    await vi.waitFor(() => expect(getRun('a')?.finished).toBe(true))

    expect(getRun('a')?.error?.retryAfterAt).toBeNull()
  })
})

describe('请求参数', () => {
  it('把会话 id 交给传输层：服务端靠它定位本会话的沙箱机器', async () => {
    finishingStream({ type: 'done' })

    start()
    await vi.waitFor(() => expect(mocks.streamChat).toHaveBeenCalled())

    expect(mocks.streamChat).toHaveBeenCalledWith(expect.objectContaining({ sessionId: 'a' }))
  })
})

describe('审批续跑的写入顺序', () => {
  const resume = async (
    extra: { onStart?: () => void; serverRunId?: string | null } = {},
  ) => {
    const { resumeApprovalRun } = await import('./chat-runs')
    return resumeApprovalRun({
      sessionId: 'a',
      assistantMsgId: 'm_a',
      decisions: { t1: true },
      toolCalls: [{ tool_call_id: 't1', tool_name: 'delete_file', args: '{}' }],
      model: null,
      reasoningEffort: null,
      permissions: null,
      approvalToken: 'tok',
      ...extra,
    })
  }

  it('清理仍排在本轮写入之前（清空不能擦掉刚流出的内容）', async () => {
    const order: string[] = []
    mocks.update.mockImplementation(async () => {
      order.push('update')
      return 1
    })
    mocks.streamChat.mockImplementation(async function* () {
      order.push('stream')
      yield { type: 'done' } as const
    })

    await expect(resume()).resolves.toBe(true)
    await vi.waitFor(() => expect(order).toContain('stream'))

    // 清理挂在 run 内部（拿到跨标签锁之后、开流之前）：既不会排到 saveProgress /
    // saveFinal 之后把新内容擦掉，也不会在起跑失败时提前把记录毁掉
    expect(order[0]).toBe('update')
    expect(mocks.update.mock.calls[0][1]).toEqual(
      expect.objectContaining({ content: '', approval: null }),
    )
  })

  it('本页槽位被占时起跑返回 false，且一行都不动（正文与审批卡片原样保留）', async () => {
    pendingStream({ type: 'content', delta: '本页正在生成' })
    start()
    await vi.waitFor(() => expect(getRun('a')?.content).toBe('本页正在生成'))

    mocks.update.mockClear()
    await expect(resume()).resolves.toBe(false)
    // 关键：库里的 content / approval 没有被清空，刷新后审批卡片仍然在，用户还能再点
    expect(mocks.update).not.toHaveBeenCalled()
  })

  it('拿到跨标签锁之后才调用 onStart，且排在清空旧记录之前', async () => {
    const locks = fakeLocks()
    vi.stubGlobal('navigator', { locks })
    const order: string[] = []
    let heldAtStart = -1
    mocks.update.mockImplementation(async () => {
      order.push('update')
      return 1
    })
    finishingStream({ type: 'done' })

    await expect(
      resume({
        onStart: () => {
          // 本页占着锁：审批的「本次会话允许」到这一刻才允许落盘
          heldAtStart = locks.held.size
          order.push('start')
        },
      }),
    ).resolves.toBe(true)
    await vi.waitFor(() => expect(order).toContain('update'))

    expect(heldAtStart).toBe(1)
    // 写盘/清空都排在本轮任何落库之前（清空不能擦掉刚流出的内容）
    expect(order.indexOf('start')).toBeGreaterThanOrEqual(0)
    expect(order.indexOf('start')).toBeLessThan(order.indexOf('update'))
  })

  it('没有 Web Locks 时运行照常起跑，onStart 也照常调用（授权不能在这个浏览器上永远不落盘）', async () => {
    // beforeEach 已把 navigator 置空：acquireRunLock 返回 unsupported
    const onStart = vi.fn()
    finishingStream({ type: 'done' })

    await expect(resume({ onStart })).resolves.toBe(true)
    await vi.waitFor(() => expect(getRun('a')?.finished).toBe(true))

    expect(onStart).toHaveBeenCalledTimes(1)
    expect(mocks.update).toHaveBeenCalled()
  })

  it('续跑把待审批记录的 serverRunId 作为 runId 交给传输层（服务端据此绑定同一后台 run）', async () => {
    finishingStream({ type: 'done' })

    await expect(resume({ serverRunId: 'run_approval1' })).resolves.toBe(true)
    await vi.waitFor(() => expect(getRun('a')?.finished).toBe(true))

    expect(mocks.streamChat.mock.calls[0][0]).toEqual(
      expect.objectContaining({ approvals: { t1: true }, runId: 'run_approval1' }),
    )
  })

  it('跨标签锁被抢时不调用 onStart（本次授权不落盘），也不写库', async () => {
    const locks = fakeLocks(['bennett:chat-run:a'])
    vi.stubGlobal('navigator', { locks })
    const onStart = vi.fn()

    await expect(resume({ onStart })).resolves.toBe(true)
    await vi.waitFor(() => expect(getRun('a')?.finished).toBe(true))

    expect(onStart).not.toHaveBeenCalled()
    expect(mocks.update).not.toHaveBeenCalled()
  })

  it('续跑失败且本轮无产出时还原原回答与审批卡（错误仍保留）', async () => {
    const approval = {
      toolCalls: [
        {
          toolCallId: 't1',
          toolName: 'delete_file',
          argsText: '{}',
          description: '',
          riskLevel: 'safe_write',
        },
      ],
      token: 'tok',
    }
    mocks.record = {
      id: 'm_a',
      sessionId: 'a',
      role: 'assistant',
      content: '原回答不能被失败覆盖',
      toolCalls: [{ toolCallId: 't1', toolName: 'delete_file', argsText: '{}', status: 'complete' }],
      approval,
      createdAt: 1,
    } as MessageRecord

    // 回执过期/跨设备 token 为空：服务端必然拒绝
    finishingStream({ type: 'error', message: '审批信息已失效或已被使用', retryable: false })

    await expect(resume()).resolves.toBe(true)
    await vi.waitFor(() => expect(getRun('a')?.finished).toBe(true))

    const final = mocks.update.mock.calls.at(-1)?.[1] ?? {}
    expect(final.content).toBe('原回答不能被失败覆盖')
    expect(final.approval).toEqual(approval)
    expect(final.error).toEqual(
      expect.objectContaining({ message: '审批信息已失效或已被使用' }),
    )
  })

  it('跨标签锁被抢时保留原记录（不落库），并给一条可见的 toast 提示', async () => {
    const { getToasts } = await import('./toast')
    const locks = fakeLocks(['bennett:chat-run:a'])
    vi.stubGlobal('navigator', { locks })

    await expect(resume()).resolves.toBe(true)
    await vi.waitFor(() => expect(getRun('a')?.finished).toBe(true))

    // 改动前这里会 appendNotice + saveFinal，把上一轮的正文和审批卡片整行覆盖掉：
    // 那批调用就此失去唯一的审批入口（刷新也回不来）
    expect(mocks.update).not.toHaveBeenCalled()
    expect(getRun('a')?.content).toBe('')
    expect(getRun('a')?.approval).toBeNull()
    expect(getToasts().some((toast) => toast.message.includes('审批未提交'))).toBe(true)
  })
})

/**
 * M3：「忽略」必须同时清内存与库。
 *
 * 只清库时屏幕上的卡片不动（`ChatProvider` 的 dbMessages 是快照，不是 live query）；
 * 只清内存时刷新/下次 pull 会把卡片拉回来。两条都得锁住。
 */
describe('忽略审批（dismissApproval）', () => {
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

  it('清掉内存 run 上的 approval（卡片立刻消失，不必等回读）', async () => {
    const { dismissApproval } = await import('./chat-runs')
    // 审批轮是「本轮最后一条事件，然后本轮结束」：流吐完 approval_required 就收尾
    finishingStream(approvalEvent)
    start()
    await vi.waitFor(() => expect(getRun('a')?.finished).toBe(true))
    expect(getRun('a')!.approval).not.toBeNull()

    dismissApproval('m_a')

    // 不清内存：覆盖层仍是带 approval 的旧对象，而 dbMessages 快照不会自己更新
    expect(getRun('a')).not.toBeNull()
    expect(getRun('a')!.approval).toBeNull()
  })

  it('同时把库里的 approval 写成 null（刷新后卡片不再出现）', async () => {
    const { dismissApproval } = await import('./chat-runs')
    finishingStream(approvalEvent)
    start()
    await vi.waitFor(() => expect(getRun('a')?.finished).toBe(true))

    mocks.update.mockClear()
    dismissApproval('m_a')

    expect(mocks.update).toHaveBeenCalledWith('m_a', { approval: null })
  })

  it('消息 id 为空时是空操作（不写库、不抛错）', async () => {
    const { dismissApproval } = await import('./chat-runs')
    start()
    await vi.waitFor(() => expect(getRun('a')).not.toBeNull())

    mocks.update.mockClear()
    expect(() => dismissApproval('')).not.toThrow()
    expect(mocks.update).not.toHaveBeenCalled()
  })
})

describe('resumePersistedServerRun（刷新恢复）', () => {
  const halfRecord = (overrides: Partial<MessageRecord> = {}): MessageRecord =>
    ({
      id: 'm_a',
      sessionId: 'a',
      role: 'assistant',
      content: '半截',
      createdAt: 1,
      incomplete: true,
      serverRunId: 'run_resume1',
      lastSeq: 1,
      ...overrides,
    }) as MessageRecord

  it('快照在途、记录带游标：按 lastSeq 续看并把终态落库', async () => {
    mocks.fetchChatRunSnapshot.mockResolvedValue({
      run_id: 'run_resume1',
      state: 'running',
      segment_no: 1,
      last_seq: 3,
    })
    mocks.streamRunEvents.mockImplementation(async function* (
      _runId: string,
      _afterSeq: number,
      params: { onSeq?: (seq: number) => void },
    ) {
      params.onSeq?.(2)
      yield { type: 'content', delta: '后续' } as ChatEvent
      params.onSeq?.(3)
      yield { type: 'done' } as ChatEvent
    })

    await resumePersistedServerRun('a', [halfRecord()])

    await vi.waitFor(() => expect(getRun('a')?.finished).toBe(true))
    expect(mocks.streamRunEvents).toHaveBeenCalledWith('run_resume1', 1, expect.anything())
    expect(mocks.update).toHaveBeenCalledWith(
      'm_a',
      expect.objectContaining({ content: '半截后续', serverRunId: 'run_resume1', lastSeq: 3, incomplete: false }),
    )
  })

  it('快照读不到（开关关闭/不存在）：不续看、不建内存 run', async () => {
    mocks.fetchChatRunSnapshot.mockResolvedValue(null)

    await resumePersistedServerRun('a', [halfRecord({ serverRunId: 'run_resume2' })])

    expect(mocks.streamRunEvents).not.toHaveBeenCalled()
    expect(getRun('a')).toBeFalsy()
  })

  it('记录没有 serverRunId（老路径）：连快照请求都不发', async () => {
    await resumePersistedServerRun('a', [halfRecord({ serverRunId: null })])

    expect(mocks.fetchChatRunSnapshot).not.toHaveBeenCalled()
    expect(mocks.streamRunEvents).not.toHaveBeenCalled()
  })

  it('同一 run 只尝试一次：重复回读不重复发请求', async () => {
    mocks.fetchChatRunSnapshot.mockResolvedValue(null)

    await resumePersistedServerRun('a', [halfRecord({ serverRunId: 'run_resume3' })])
    await resumePersistedServerRun('a', [halfRecord({ serverRunId: 'run_resume3' })])

    expect(mocks.fetchChatRunSnapshot).toHaveBeenCalledTimes(1)
  })

  it('快照已 completed 且续看没有新事件：已完成的记录不再被重新标成 incomplete', async () => {
    // pagehide 在 done 之后、finishRun 之前补写：记录是 incomplete，但游标已经到 last_seq。
    // 刷新后快照为 completed，streamRunEvents 从 last_seq 续看一条事件也没有。
    mocks.fetchChatRunSnapshot.mockResolvedValue({
      run_id: 'run_done1',
      state: 'completed',
      segment_no: 1,
      last_seq: 3,
    })
    mocks.streamRunEvents.mockImplementation(async function* () {
      // 没有新事件
    })

    await resumePersistedServerRun('a', [
      halfRecord({ serverRunId: 'run_done1', lastSeq: 3, content: '完整回答' }),
    ])
    await vi.waitFor(() => expect(getRun('a')?.finished).toBe(true))

    const run = getRun('a')!
    expect(run.incomplete).toBe(false)
    expect(mocks.update).toHaveBeenLastCalledWith(
      'm_a',
      expect.objectContaining({ content: '完整回答', incomplete: false }),
    )
  })
})

describe('stopChatRun（停止键：灰度路径先请求取消再断跟随）', () => {
  it('已绑 serverRunId：先调取消端点（本地 signal 此时未 abort），后 abort 本地控制器', async () => {
    const gate = new Promise<void>(() => {})
    mocks.streamChat.mockImplementation(async function* (params: { onRunId?: (id: string) => void }) {
      params.onRunId?.('run_stop1')
      yield { type: 'content', delta: 'A' } as ChatEvent
      await gate
    })
    const order: string[] = []
    mocks.cancelChatRun.mockImplementation(async (runId: string) => {
      order.push(`cancel:${runId}:aborted=${String(getRun('a')?.controller.signal.aborted)}`)
      return { run_id: runId, state: 'running', segment_no: 1, last_seq: 1, cancel_requested: true }
    })

    start()
    await vi.waitFor(() => expect(getRun('a')?.serverRunId).toBe('run_stop1'))

    await stopChatRun('a')

    expect(order).toEqual(['cancel:run_stop1:aborted=false'])
    expect(getRun('a')?.controller.signal.aborted).toBe(true)
  })

  it('取消请求未获确认（null）时仍 abort 本地：停不下来比多跑一轮更糟', async () => {
    mocks.streamChat.mockImplementation(async function* (params: { onRunId?: (id: string) => void }) {
      params.onRunId?.('run_stop2')
      yield { type: 'content', delta: 'A' } as ChatEvent
      await new Promise<void>(() => {})
    })
    mocks.cancelChatRun.mockResolvedValue(null)

    start()
    await vi.waitFor(() => expect(getRun('a')?.serverRunId).toBe('run_stop2'))

    await stopChatRun('a')

    expect(mocks.cancelChatRun).toHaveBeenCalledWith('run_stop2')
    expect(getRun('a')?.controller.signal.aborted).toBe(true)
  })

  it('没有 serverRunId（开关关/老路径）：不调取消端点，纯断开语义不变', async () => {
    pendingStream({ type: 'content', delta: 'A' })

    start()
    await vi.waitFor(() => expect(getRun('a')?.content).toBe('A'))

    await stopChatRun('a')

    expect(mocks.cancelChatRun).not.toHaveBeenCalled()
    expect(getRun('a')?.controller.signal.aborted).toBe(true)
  })

  it('run id 还没回来就点停止：记下意图，onRunId 到达后补发一次取消再断本地', async () => {
    let release!: () => void;
    const gate = new Promise<void>((resolve) => {
      release = resolve;
    });
    const order: string[] = [];
    mocks.streamChat.mockImplementation(async function* (params: {
      onRunId?: (id: string) => void;
      signal: AbortSignal;
    }) {
      await gate;
      params.onRunId?.('run_late_stop');
      // 重复回调不能把已经消费掉的意图再兑现一次
      params.onRunId?.('run_late_stop');
      await new Promise<void>((_resolve, reject) => {
        const abort = (): void => {
          order.push('abort');
          reject(Object.assign(new Error('已中止'), { name: 'AbortError' }));
        };
        if (params.signal.aborted) abort();
        else params.signal.addEventListener('abort', abort, { once: true });
      });
      yield { type: 'done' } as const;
    });
    mocks.cancelChatRun.mockImplementation(async (runId: string) => {
      order.push(`cancel:${runId}`);
      return { run_id: runId, state: 'running', segment_no: 1, last_seq: 1, cancel_requested: true };
    });

    start();
    await vi.waitFor(() => expect(mocks.streamChat).toHaveBeenCalled());

    await stopChatRun('a');

    // run id 还在路上：连接不能先断（断了就永远读不到响应头），也还发不了取消
    expect(mocks.cancelChatRun).not.toHaveBeenCalled();
    expect(getRun('a')?.controller.signal.aborted).toBe(false);

    release();
    await vi.waitFor(() => expect(getRun('a')?.finished).toBe(true));

    // 取消先于本地断观看，且整个意图只兑现一次
    expect(order).toEqual(['cancel:run_late_stop', 'abort']);
    expect(mocks.cancelChatRun).toHaveBeenCalledTimes(1);
    expect(getRun('a')?.stopped).toBe(true);
  });

  it('停止早于响应头且老服务端没有 run id：头处理完确认后立刻断本地，不一直等 id', async () => {
    let settleHeaders!: () => void;
    const gate = new Promise<void>((resolve) => {
      settleHeaders = resolve;
    });
    mocks.streamChat.mockImplementation(async function* (params: {
      onRunIdSettled?: () => void;
      signal: AbortSignal;
    }) {
      await gate;
      params.onRunIdSettled?.();
      await new Promise<void>((_resolve, reject) => {
        const abort = (): void =>
          reject(Object.assign(new Error('已中止'), { name: 'AbortError' }));
        if (params.signal.aborted) abort();
        else params.signal.addEventListener('abort', abort, { once: true });
      });
      yield { type: 'done' } as const;
    });

    start();
    await vi.waitFor(() => expect(mocks.streamChat).toHaveBeenCalled());

    await stopChatRun('a');
    expect(getRun('a')?.controller.signal.aborted).toBe(false);

    settleHeaders();
    await vi.waitFor(() => expect(getRun('a')?.finished).toBe(true));

    expect(mocks.cancelChatRun).not.toHaveBeenCalled();
    expect(getRun('a')?.stopped).toBe(true);
  });

  it('取消请求在飞期间旧 run 结束、同会话起了新 run：不误伤新 run 的控制器', async () => {
    let releaseCancel!: (snapshot: unknown) => void;
    mocks.cancelChatRun.mockImplementation(
      () =>
        new Promise((resolve) => {
          releaseCancel = resolve;
        }),
    );

    let releaseFirst!: () => void;
    mocks.streamChat.mockImplementationOnce(async function* (params: {
      onRunId?: (id: string) => void;
    }) {
      params.onRunId?.('run_stop_old');
      yield { type: 'content', delta: 'A' } as ChatEvent;
      await new Promise<void>((resolve) => {
        releaseFirst = resolve;
      });
      yield { type: 'done' } as const;
    });

    start();
    await vi.waitFor(() => expect(getRun('a')?.serverRunId).toBe('run_stop_old'));

    const stopping = stopChatRun('a');
    await vi.waitFor(() => expect(mocks.cancelChatRun).toHaveBeenCalledWith('run_stop_old'));

    // 取消请求还在等：旧 run 自己走到了终点
    releaseFirst();
    await vi.waitFor(() => expect(getRun('a')?.finished).toBe(true));

    mocks.streamChat.mockImplementationOnce(async function* (params: {
      onRunId?: (id: string) => void;
      signal: AbortSignal;
    }) {
      params.onRunId?.('run_stop_new');
      yield { type: 'content', delta: 'B' } as ChatEvent;
      await new Promise<void>((_resolve, reject) => {
        const abort = (): void =>
          reject(Object.assign(new Error('已中止'), { name: 'AbortError' }));
        if (params.signal.aborted) abort();
        else params.signal.addEventListener('abort', abort, { once: true });
      });
    });

    const next = startChatRun({
      sessionId: 'a',
      assistantMsgId: 'm_b',
      model: null,
      reasoningEffort: null,
    });
    expect(next).not.toBeNull();
    await vi.waitFor(() => expect(getRun('a')?.serverRunId).toBe('run_stop_new'));

    // 取消终于回包：只该 abort 当初那一个 run（它已经结束），不能碰新 run
    releaseCancel({
      run_id: 'run_stop_old',
      state: 'cancelled',
      segment_no: 1,
      last_seq: 1,
      cancel_requested: true,
    });
    await stopping;

    expect(next!.controller.signal.aborted).toBe(false);
    expect(getRun('a')).toBe(next);

    // 清理：别让悬挂的新 run 留到 afterEach
    next!.controller.abort();
    await vi.waitFor(() => expect(getRun('a')?.finished).toBe(true));
  });
})
