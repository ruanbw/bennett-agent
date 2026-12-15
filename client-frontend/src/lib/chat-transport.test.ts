import { afterEach, describe, expect, it, vi } from 'vitest'

import { TRANSPORT_INCOMPLETE, type ChatEvent } from '../types'
import { CONNECT_TIMEOUT_MESSAGE } from './api'
import { API_BASE_URL } from './constants'
import {
  CANCEL_REQUEST_TIMEOUT_MS,
  IDLE_TIMEOUT_MS,
  MAX_FRAME_CHARS,
  PRE_HEADER_TIMEOUT_MS,
  cancelChatRun,
  streamChat,
  streamRunEvents,
} from './chat-transport'
import { describeConnectionFailure } from './connection-failure'

const encoder = new TextEncoder()

/** 原始字节分片：跨 chunk 的多字节 UTF-8 序列只有这样才测得出来。 */
function bodyFromBytes(chunks: Uint8Array[], cancel?: () => void): ReadableStream<Uint8Array> {
  return new ReadableStream({
    start(controller) {
      for (const chunk of chunks) controller.enqueue(chunk)
      controller.close()
    },
    cancel,
  })
}

/** 按给定分片构造响应体，用来验证「网络分片边界」不影响分帧。 */
function bodyFrom(chunks: string[]): ReadableStream<Uint8Array> {
  return bodyFromBytes(chunks.map((chunk) => encoder.encode(chunk)))
}

/** 永不关闭的响应体：模拟「后端还在生成」与「半开连接（不再发数据也不关闭）」。 */
function openEndedBody(chunks: string[], cancel?: () => void): ReadableStream<Uint8Array> {
  return new ReadableStream({
    start(controller) {
      for (const chunk of chunks) controller.enqueue(encoder.encode(chunk))
    },
    cancel,
  })
}

/**
 * 断言用：ChatEvent 是判别联合，字段只属于其中若干分支。用例只读 type/delta/damaged，
 * 这里放宽一次，免得每处断言都写 Extract<>。
 */
type AssertedEvent = ChatEvent & { delta?: string; damaged?: boolean }

/** 用例不关心取消：给一个永不 abort 的真实 signal（契约把它标成必填）。 */
const NO_SIGNAL = new AbortController().signal

/** 会话标识：形状要与服务端的 `^sess_[A-Za-z0-9_-]{1,59}$` 一致（见 `session-id.ts`）。 */
const SESSION_ID = 'sess_frontendtest0001'

interface StubFetchOptions {
  ok?: boolean
  status?: number
  body?: ReadableStream<Uint8Array> | null
  json?: () => Promise<unknown>
  headers?: Record<string, string>
}

/** 只声明用例读到的那些 init 字段；真实调用不由这个 mock 的签名做类型校验。 */
interface StubFetchInit {
  method: string
  body: string
  signal?: AbortSignal
}

function stubFetch({ ok = true, status = 200, body = null, json, headers = {} }: StubFetchOptions = {}) {
  const fetchMock = vi.fn(async (_url: string, _init: StubFetchInit) => ({
    ok,
    status,
    body,
    headers: { get: (name: string) => headers[name] ?? null },
    json: json ?? (async () => ({})),
  }))
  vi.stubGlobal('fetch', fetchMock)
  return fetchMock
}

/** sse-starlette 实际发出的分帧（CRLF，实测自 /api/chat）。 */
const frame = (payload: object) => `data: ${JSON.stringify(payload)}\r\n\r\n`

async function collectFrom(body: ReadableStream<Uint8Array>): Promise<AssertedEvent[]> {
  stubFetch({ body })
  const events: AssertedEvent[] = []
  for await (const event of streamChat({
    sessionId: SESSION_ID,
    model: 'm',
    reasoningEffort: null,
    messages: [],
    signal: NO_SIGNAL,
  })) {
    events.push(event)
  }
  return events
}

const collect = (chunks: string[]): Promise<AssertedEvent[]> => collectFrom(bodyFrom(chunks))
const collectBytes = (chunks: Uint8Array[]): Promise<AssertedEvent[]> => collectFrom(bodyFromBytes(chunks))

/** 只关心「整条流跑完」的场景（错误响应、异常传播）。 */
async function drain(): Promise<void> {
  for await (const _ of streamChat({
    sessionId: SESSION_ID,
    model: null,
    reasoningEffort: null,
    messages: [],
    signal: NO_SIGNAL,
  })) {
    // 消费掉
  }
}

/** 让挂起的微任务跑干净：fake timers 下没有宏任务可用，只能靠 await 让出队列。 */
async function settle(): Promise<void> {
  for (let i = 0; i < 25; i += 1) await Promise.resolve()
}

afterEach(() => {
  vi.unstubAllGlobals()
})

describe('请求体', () => {
  it('发送 model / reasoning_effort / messages，且不再发送已废弃的 stream 字段', async () => {
    const fetchMock = stubFetch({ body: bodyFrom([frame({ type: 'done' })]) })

    for await (const _ of streamChat({
      sessionId: SESSION_ID,
      model: 'openai/gpt-4o',
      reasoningEffort: 'high',
      messages: [{ role: 'user', content: '你好' }],
      signal: NO_SIGNAL,
    })) {
      // 消费掉
    }

    const [url, init] = fetchMock.mock.calls[0]
    expect(url).toBe(`${API_BASE_URL}/api/chat`)
    expect(init.method).toBe('POST')
    expect(JSON.parse(init.body)).toEqual({
      model: 'openai/gpt-4o',
      reasoning_effort: 'high',
      messages: [{ role: 'user', content: '你好' }],
      // 服务端靠它定位本会话的沙箱机器，漏掉的话沙箱工具会回「当前会话缺少会话标识」
      session_id: SESSION_ID,
    })
  })

  it('有锚点时按 snake_case 带上 context_anchor', async () => {
    const fetchMock = stubFetch({ body: bodyFrom([frame({ type: 'done' })]) })

    for await (const _ of streamChat({
      sessionId: SESSION_ID,
      model: 'openai/gpt-4o',
      reasoningEffort: null,
      messages: [
        { role: 'user', content: '问' },
        { role: 'assistant', content: '答' },
        { role: 'user', content: '再问' },
      ],
      contextAnchor: { messageIndex: 1, contextTokens: 1065 },
      signal: NO_SIGNAL,
    })) {
      // 消费掉
    }

    const [url, init] = fetchMock.mock.calls[0]
    expect(JSON.parse(init.body)).toEqual({
      model: 'openai/gpt-4o',
      reasoning_effort: null,
      messages: [
        { role: 'user', content: '问' },
        { role: 'assistant', content: '答' },
        { role: 'user', content: '再问' },
      ],
      context_anchor: { message_index: 1, context_tokens: 1065 },
      session_id: SESSION_ID,
    })
    void url
  })

  it('没有锚点时整个字段都不出现（老后端不认识它也能照常跑）', async () => {
    const fetchMock = stubFetch({ body: bodyFrom([frame({ type: 'done' })]) })

    for await (const _ of streamChat({
      sessionId: SESSION_ID,
      model: null,
      reasoningEffort: null,
      messages: [{ role: 'user', content: '你好' }],
      signal: NO_SIGNAL,
    })) {
      // 消费掉
    }

    const [, init] = fetchMock.mock.calls[0]
    expect('context_anchor' in JSON.parse(init.body)).toBe(false)
  })

  it('带 syncHead 时按 sync_head 上行，messages 仍照常全量发送', async () => {
    const fetchMock = stubFetch({ body: bodyFrom([frame({ type: 'done' })]) })

    for await (const _ of streamChat({
      sessionId: SESSION_ID,
      model: null,
      reasoningEffort: null,
      messages: [{ role: 'user', content: '你好' }],
      syncHead: 42,
      signal: NO_SIGNAL,
    })) {
      // 消费掉
    }

    const [, init] = fetchMock.mock.calls[0]
    const body = JSON.parse(init.body)
    expect(body.sync_head).toBe(42)
    // 一期只加透传、不改行为：回放仍在请求体里（服务端回落路径与入口校验都要它）
    expect(body.messages).toEqual([{ role: 'user', content: '你好' }])
  })

  it('没有 syncHead（或非法值）时整个字段都不出现，老路径逐字不变', async () => {
    for (const syncHead of [undefined, null, -1, 1.5] as const) {
      const fetchMock = stubFetch({ body: bodyFrom([frame({ type: 'done' })]) })

      for await (const _ of streamChat({
        sessionId: SESSION_ID,
        model: null,
        reasoningEffort: null,
        messages: [{ role: 'user', content: '你好' }],
        syncHead,
        signal: NO_SIGNAL,
      })) {
        // 消费掉
      }

      const [, init] = fetchMock.mock.calls[0]
      expect('sync_head' in JSON.parse(init.body)).toBe(false)
    }
  })

  it('旧格式 id（含下划线）照常发出：同步接口一直认它，聊天不能反过来拒绝', async () => {
    const fetchMock = stubFetch({ body: bodyFrom([frame({ type: 'done' })]) })

    for await (const _ of streamChat({
      sessionId: 'sess_1729000000000_ab12cd34',
      model: null,
      reasoningEffort: null,
      messages: [],
      signal: NO_SIGNAL,
    })) {
      // 消费掉
    }

    const [, init] = fetchMock.mock.calls[0]
    expect(JSON.parse(init.body).session_id).toBe('sess_1729000000000_ab12cd34')
  })

  it('形状不合法的会话 id 整个字段都不出现：服务端会 422，不能拿整轮对话赌', async () => {
    const fetchMock = stubFetch({ body: bodyFrom([frame({ type: 'done' })]) })

    for await (const _ of streamChat({
      sessionId: 'not-a-session',
      model: null,
      reasoningEffort: null,
      messages: [{ role: 'user', content: '你好' }],
      signal: NO_SIGNAL,
    })) {
      // 消费掉
    }

    const [, init] = fetchMock.mock.calls[0]
    expect('session_id' in JSON.parse(init.body)).toBe(false)
    // 其余字段照常发出：这个会话只是用不了沙箱，聊天本身不该受影响
    expect(JSON.parse(init.body).messages).toEqual([{ role: 'user', content: '你好' }])
  })

  it('把调用的 signal 接到请求上：点停止仍能中止这一跳', async () => {
    const controller = new AbortController()
    const fetchMock = stubFetch({ body: bodyFrom([frame({ type: 'done' })]) })

    for await (const _ of streamChat({
      sessionId: SESSION_ID,
      model: null,
      reasoningEffort: null,
      messages: [],
      signal: controller.signal,
    })) {
      // 消费掉
    }

    // apiFetch 会把「调用方 signal」与「等响应头超时」合成同一条退出路径，所以交给
    // fetch 的不再是同一个对象；但联动必须还在，否则用户点停止时请求停不下来。
    const forwarded = fetchMock.mock.calls[0][1].signal
    expect(forwarded).not.toBeUndefined()

    controller.abort()
    expect(forwarded?.aborted).toBe(true)
    // 用户主动停是 AbortError（chat-runs 据此标成「已停止」），不能变成超时
    expect(forwarded?.reason.name).toBe('AbortError')
  })

  it('响应头迟迟不回来：到点以 TimeoutError 收尾，而不是永久挂住', async () => {
    // 旧实现只在拿到 response.body **之后**才开始计时，而传了 signal 时 timeoutMs
    // 还会被忽略——反代建连挂住时用户对着「生成中」无限等待，只能手动点停止。
    vi.useFakeTimers()
    try {
      vi.stubGlobal(
        'fetch',
        vi.fn(
          (_url: string, init: { signal?: AbortSignal }) =>
            new Promise((_resolve, reject) => {
              const signal = init.signal
              if (!signal) return
              if (signal.aborted) {
                reject(signal.reason)
                return
              }
              signal.addEventListener('abort', () => reject(signal.reason), { once: true })
            })
        )
      )

      let settled = false
      const outcome = drain().then(
        () => {
          settled = true
          return null
        },
        (err: unknown) => {
          settled = true
          return err
        }
      )

      await vi.advanceTimersByTimeAsync(PRE_HEADER_TIMEOUT_MS - 1)
      expect(settled).toBe(false)

      await vi.advanceTimersByTimeAsync(2)
      const err = await outcome

      expect(err).toBeInstanceOf(DOMException)
      // 名字能区分于「连不上」（fetch 自己抛 TypeError）与「用户停止」（AbortError）
      expect((err as DOMException).name).toBe('TimeoutError')
      expect((err as Error).message).toBe(CONNECT_TIMEOUT_MESSAGE)
    } finally {
      vi.useRealTimers()
    }
  })
})

describe('分帧解析', () => {
  it('逐个产出事件', async () => {
    const events = await collect([
      frame({ type: 'thinking', delta: '嗯' }),
      frame({ type: 'content', delta: '你好' }),
      frame({ type: 'done' }),
    ])

    expect(events.map((e) => e.type)).toEqual(['thinking', 'content', 'done'])
    expect(events[1].delta).toBe('你好')
  })

  it('真实字节级切分：在每个字节位置断开都不影响分帧', async () => {
    // 用码点切分（[...whole]）每片都是完整汉字，测不出「多字节序列跨 chunk」——
    // 那才是 TextDecoder 需要 stream:true 的原因。这里按字节切。
    const bytes = encoder.encode(frame({ type: 'content', delta: '你好' }) + frame({ type: 'done' }))

    for (let split = 1; split < bytes.length; split += 1) {
      const events = await collectBytes([bytes.slice(0, split), bytes.slice(split)])

      expect(events.map((e) => e.type)).toEqual(['content', 'done'])
      expect(events[0].delta).toBe('你好')
    }
  })

  it('接受 LF 结尾的帧（非所有服务端都用 CRLF）', async () => {
    const events = await collect(['data: {"type":"done"}\n\n'])

    expect(events.map((e) => e.type)).toEqual(['done'])
  })

  it('接受单独 CR 结尾的帧与行（WHATWG 要求三种行尾都认）', async () => {
    // 只写 `\r?\n` 时这种流一个事件都产不出，最后报「回复可能不完整」——症状与
    // 「模型没回答」一模一样，排查会被带偏。注意帧内还有一行 data，故两边都要认 CR。
    const events = await collect(['data: {"type":"content",\rdata: "delta":"x"}\r\r', 'data: {"type":"done"}\r\r'])

    expect(events.map((e) => e.type)).toEqual(['content', 'done'])
    expect(events[0].delta).toBe('x')
  })

  it('忽略心跳注释与空帧', async () => {
    const events = await collect([': ping\r\n\r\n', '\r\n', frame({ type: 'done' })])

    expect(events.map((e) => e.type)).toEqual(['done'])
  })

  // 规范里空行 = 两个连续的行终止符，每个都可以是 CRLF / LF / CR，共 9 种组合。
  // 旧实现的正则只写了 `\r\n\r\n|\n\n|\r\r`，其余几种会让整条流一个事件都产不出
  // （最后报「回复可能不完整」，症状与「模型没回答」一模一样）。
  const LINE_ENDINGS = ['\r\n', '\n', '\r'] as const
  const BLANK_LINES = LINE_ENDINGS.flatMap((first) => LINE_ENDINGS.map((second) => first + second)).filter(
    // `\r` + `\n` 是**一个** CRLF（规范里 CRLF 整体算一个行终止符），不是空行——
    // 它落在下面的「多行 data」与「跨分片」用例里，不该出现在空行表里。
    (blankLine) => blankLine !== '\r\n',
  )

  it.each(BLANK_LINES)('空行由任意两种行终止符组成（%j）都能切出帧', async (blankLine) => {
    const events = await collect([
      `data: {"type":"content","delta":"x"}${blankLine}data: {"type":"done"}${blankLine}`,
    ])

    expect(events.map((e) => e.type)).toEqual(['content', 'done'])
    expect(events[0].delta).toBe('x')
  })

  it.each(['\r\n\n', '\n\r\n', '\r\r\n'])('混合行尾 %j 同样切出两帧', async (blankLine) => {
    const events = await collect([
      `data: {"type":"thinking","delta":"嗯"}${blankLine}`,
      `data: {"type":"done"}${blankLine}`,
    ])

    expect(events.map((e) => e.type)).toEqual(['thinking', 'done'])
  })

  it('行终止符被网络分片切开（CRLF 的 CR 与 LF 分属两片）也不会多切或少切一帧', async () => {
    // 末尾的孤立 CR 若当场当成行结束，CRLF 会被读成「行结束 + 空行」，凭空多出一个帧边界
    const events = await collect([
      'data: {"type":"content","delta":"x"}\r\n\r',
      '\ndata: {"type":"done"}\r\n\r',
      '\n',
    ])

    expect(events.map((e) => e.type)).toEqual(['content', 'done'])
    expect(events[0].delta).toBe('x')
  })

  it('流以孤立 CR 结尾（最后那个 CR 被扣在缓冲区里）时最后一帧不丢', async () => {
    // 末尾的 CR 可能只是 CRLF 的前半，所以它一直被留到流结束；收尾时必须把它当作
    // 行终止符处理，否则这一帧永远等不到空行。
    const events = await collect(['data: {"type":"done"}\r\r'])

    expect(events.map((e) => e.type)).toEqual(['done'])
  })

  it('多行 data 用换行拼接后再解析', async () => {
    // 服务端把 JSON 拆到多行 data 上（SSE 规范允许）
    const payload = '{"type":"content",\n"delta":"x"}'
    const [first, second] = payload.split('\n')
    const events = await collect([`data: ${first}\ndata: ${second}\r\n\r\n`, frame({ type: 'done' })])

    expect(events[0]).toEqual({ type: 'content', delta: 'x' })
  })

  it('流结束时缓冲区里的最后一帧不会丢（服务端没以空行收尾）', async () => {
    const events = await collect(['data: {"type":"done"}'])

    expect(events.map((e) => e.type)).toEqual(['done'])
  })

  it('正文里的换行不会撕裂分帧（JSON 已转义）', async () => {
    const events = await collect([frame({ type: 'content', delta: '第一行\n第二行' }), frame({ type: 'done' })])

    expect(events[0].delta).toBe('第一行\n第二行')
    expect(events).toHaveLength(2)
  })
})

describe('损坏与中断', () => {
  it('无法解析的帧被跳过，且标记为 damaged', async () => {
    const consoleError = vi.spyOn(console, 'error').mockImplementation(() => {})
    try {
      const events = await collect(['data: {不是 JSON}\r\n\r\n', frame({ type: 'content', delta: 'ok' })])
      const incomplete = events.at(-1)!

      expect(events[0]).toEqual({ type: 'content', delta: 'ok' })
      expect(incomplete.type).toBe(TRANSPORT_INCOMPLETE)
      expect(incomplete.damaged).toBe(true)
      expect(consoleError).toHaveBeenCalled()
    } finally {
      consoleError.mockRestore()
    }
  })

  it.each(['null', '123', '{}'])('形状不对的载荷 %s 走解析错误路径，而不是把 JS 报错抛给用户', async (payload) => {
    // 旧实现只做 `JSON.parse(...) as ChatEvent`：`data: null` 被原样产出，紧接着
    // `event.type` 抛 TypeError，整条流断在这里，用户看到的是原始 JS 报错。
    const consoleError = vi.spyOn(console, 'error').mockImplementation(() => {})
    try {
      const events = await collect([`data: ${payload}\r\n\r\n`, frame({ type: 'content', delta: 'ok' })])

      expect(events.map((e) => e.type)).toEqual(['content', TRANSPORT_INCOMPLETE])
      expect(events.at(-1)?.damaged).toBe(true)
      expect(consoleError).toHaveBeenCalled()
    } finally {
      consoleError.mockRestore()
    }
  })

  it('合法事件不受形状校验影响（未知类型留给 store 忽略）', async () => {
    const events = await collect([
      frame({ type: 'thinking', delta: '嗯' }),
      frame({ type: 'brand_new_event', anything: 1 }),
      frame({ type: 'done' }),
    ])

    expect(events.map((e) => e.type)).toEqual(['thinking', 'brand_new_event', 'done'])
  })

  it('流截断在汉字中间：残留的半个多字节序列不会被静默吞掉', async () => {
    const consoleError = vi.spyOn(console, 'error').mockImplementation(() => {})
    try {
      // 真实字节切分：切在后一个「好」的 3 字节中间（其后还有 `"}` + CRLFCRLF 共 6 字节）
      const bytes = encoder.encode(frame({ type: 'content', delta: '你好' }))
      const cut = bytes.length - 7

      const events = await collectBytes([bytes.slice(0, cut)])

      expect(events.map((e) => e.type)).toEqual([TRANSPORT_INCOMPLETE])
      expect(events.at(-1)?.damaged).toBe(true)
      // flush 之前这半个序列被 decoder 丢在原地，诊断里连替换字符都看不到
      const payload = consoleError.mock.calls.at(-1)?.[3] as string
      expect(payload.endsWith('\uFFFD')).toBe(true)
    } finally {
      consoleError.mockRestore()
    }
  })

  it('缺少 done 时合成 INCOMPLETE 事件', async () => {
    const events = await collect([frame({ type: 'content', delta: '半截' })])

    expect(events.map((e) => e.type)).toEqual(['content', TRANSPORT_INCOMPLETE])
    expect(events.at(-1)!.damaged).toBe(false)
  })

  it('收到 done 就不再补 INCOMPLETE', async () => {
    const events = await collect([frame({ type: 'content', delta: '完整' }), frame({ type: 'done' })])

    expect(events.map((e) => e.type)).toEqual(['content', 'done'])
  })

  it('error 也是合法终止事件，不该再补 INCOMPLETE', async () => {
    // 服务端契约是「以 done **或 error** 收尾」。只认 done 会把正常的错误路径
    // 误判成「连接中断」——用户先看到错误、又看到一句「连接已中断」，既错又重复。
    // 这是用真实服务端字节验证时发现的缺陷。
    const events = await collect([frame({ type: 'error', message: '生成异常，请重试（错误编号 abc123）' })])

    expect(events.map((e) => e.type)).toEqual(['error'])
  })

  it('丢过帧但最后收到了 done，仍然要告知内容有缺损', async () => {
    // 否则用户会在不知情的情况下读到残缺回复：done 只说明流干净结束了，
    // 不能抹掉中途已经丢掉的那一帧。
    const consoleError = vi.spyOn(console, 'error').mockImplementation(() => {})
    try {
      const events = await collect([
        'data: {不是 JSON}\r\n\r\n',
        frame({ type: 'content', delta: 'ok' }),
        frame({ type: 'done' }),
      ])

      expect(events.map((e) => e.type)).toEqual(['content', 'done', TRANSPORT_INCOMPLETE])
      expect(events.at(-1)?.damaged).toBe(true)
    } finally {
      consoleError.mockRestore()
    }
  })

  it('正常流读取结束后释放 reader 锁', async () => {
    const stream = bodyFrom([frame({ type: 'content', delta: 'ok' }), frame({ type: 'done' })])
    stubFetch({ body: stream })

    for await (const _ of streamChat({ sessionId: SESSION_ID, model: null, reasoningEffort: null, messages: [], signal: NO_SIGNAL })) {
      // 消费掉
    }

    // 若 releaseLock 没有被调用，locked 会为 true，并且再次 getReader 会抛出 TypeError
    expect(stream.locked).toBe(false)
  })

  it('流解析发生中断/异常时仍 cancel 底层流并释放 reader 锁', async () => {
    const cancel = vi.fn()
    const stream = openEndedBody([frame({ type: 'content', delta: 'ok' })], cancel)
    stubFetch({ body: stream })

    await expect(
      (async () => {
        for await (const _ of streamChat({ sessionId: SESSION_ID, model: null, reasoningEffort: null, messages: [], signal: NO_SIGNAL })) {
          throw new Error('中途打断')
        }
      })(),
    ).rejects.toThrow('中途打断')

    // 只 releaseLock 不会关闭流：后端会继续生成，连接也不会释放
    expect(cancel).toHaveBeenCalledTimes(1)
    expect(stream.locked).toBe(false)
  })

  it('提前 break 时 cancel 底层流，不让后端继续消耗额度', async () => {
    const cancel = vi.fn()
    stubFetch({ body: openEndedBody([frame({ type: 'content', delta: '边流边看' })], cancel) })

    for await (const _ of streamChat({ sessionId: SESSION_ID, model: null, reasoningEffort: null, messages: [], signal: NO_SIGNAL })) {
      break
    }

    expect(cancel).toHaveBeenCalledTimes(1)
  })

  it('用户中止的 AbortError 原样上抛：清理期的 cancel 报错不覆盖它', async () => {
    // 真实场景：signal abort 后响应体已 errored，此时再 cancel 会以同一个错误 reject
    // （规范如此）。清理动作必须吞掉它——chat-runs 靠 err.name === 'AbortError' 分辨
    // 「用户点了停止」和「请求失败」，被覆盖成别的错误就会把停止显示成失败。
    const abortError = new DOMException('The operation was aborted.', 'AbortError')
    let reads = 0
    stubFetch({
      body: new ReadableStream<Uint8Array>({
        pull(controller) {
          reads += 1
          if (reads === 1) controller.enqueue(encoder.encode(frame({ type: 'content', delta: '半截' })))
          else controller.error(abortError)
        },
        cancel: () => Promise.reject(abortError),
      }),
    })

    await expect(drain()).rejects.toMatchObject({ name: 'AbortError' })
  })

  it('空闲超过阈值没有任何字节：中止请求并按 INCOMPLETE 收尾', async () => {
    vi.useFakeTimers()
    try {
      const cancel = vi.fn()
      stubFetch({ body: openEndedBody([frame({ type: 'thinking', delta: '想' })], cancel) })

      const events: AssertedEvent[] = []
      const pump = (async () => {
        for await (const event of streamChat({ sessionId: SESSION_ID, model: null, reasoningEffort: null, messages: [], signal: NO_SIGNAL })) {
          events.push(event)
        }
      })()

      // 第一个分片到手，之后连接半开：下一次 read 永远不返回
      await settle()
      expect(events.map((e) => e.type)).toEqual(['thinking'])
      expect(cancel).not.toHaveBeenCalled()

      await vi.advanceTimersByTimeAsync(IDLE_TIMEOUT_MS + 1)
      await pump

      expect(cancel).toHaveBeenCalledTimes(1)
      expect(events.map((e) => e.type)).toEqual(['thinking', TRANSPORT_INCOMPLETE])
      expect(events.at(-1)?.damaged).toBe(false)
    } finally {
      vi.useRealTimers()
    }
  })

  it('持续有数据的长回答不会被空闲看门狗误杀', async () => {
    vi.useFakeTimers()
    try {
      const cancel = vi.fn()
      let source!: ReadableStreamDefaultController<Uint8Array>
      stubFetch({
        body: new ReadableStream<Uint8Array>({
          start(controller) {
            source = controller
          },
          cancel,
        }),
      })
      const push = (payload: object): void => source.enqueue(encoder.encode(frame(payload)))

      const events: AssertedEvent[] = []
      const pump = (async () => {
        for await (const event of streamChat({ sessionId: SESSION_ID, model: null, reasoningEffort: null, messages: [], signal: NO_SIGNAL })) {
          events.push(event)
        }
      })()

      push({ type: 'content', delta: '0' })
      await settle()

      // 每 59s 来一个分片，总时长远超阈值：只要一直有字节就不该被杀
      for (let i = 1; i <= 5; i += 1) {
        await vi.advanceTimersByTimeAsync(IDLE_TIMEOUT_MS - 1_000)
        push({ type: 'content', delta: String(i) })
        await settle()
      }

      push({ type: 'done' })
      source.close()
      await pump

      expect(events.map((e) => e.type)).toEqual([
        'content',
        'content',
        'content',
        'content',
        'content',
        'content',
        'done',
      ])
      expect(cancel).not.toHaveBeenCalled()
    } finally {
      vi.useRealTimers()
    }
  })

  it('响应没有可读流时报错而不是静默产出空流', async () => {
    stubFetch({ body: null })

    await expect(
      (async () => {
        for await (const _ of streamChat({ sessionId: SESSION_ID, model: null, reasoningEffort: null, messages: [], signal: NO_SIGNAL })) {
          // 消费掉
        }
      })(),
    ).rejects.toThrow('响应没有可读的流式主体')
  })
})

describe('错误响应', () => {
  const errorResponse = (status: number, json: () => Promise<unknown>, headers?: Record<string, string>) =>
    stubFetch({ ok: false, status, json, headers })

  it('429 带上 Retry-After 秒数，告诉用户要等多久', async () => {
    stubFetch({ ok: false, status: 429, headers: { 'Retry-After': '17' } })

    await expect(drain()).rejects.toThrow('HTTP 429: 请求过于频繁，请 17 秒后重试')
  })

  it('429 没有 Retry-After 时退回「请稍后重试」', async () => {
    stubFetch({ ok: false, status: 429 })

    await expect(drain()).rejects.toThrow('HTTP 429: 请求过于频繁，请稍后重试')
  })

  it('429 的 Retry-After 不是秒数（反代塞了别的值）时同样退回「请稍后重试」', async () => {
    stubFetch({ ok: false, status: 429, headers: { 'Retry-After': 'Wed, 21 Oct 2026 07:28:00 GMT' } })

    await expect(drain()).rejects.toThrow('HTTP 429: 请求过于频繁，请稍后重试')
  })

  it('错误带结构化 status / Retry-After，供上层决定是否给重试', async () => {
    stubFetch({ ok: false, status: 429, headers: { 'Retry-After': '17' } })

    await expect(drain()).rejects.toMatchObject({ status: 429, retryAfterSeconds: 17 })
  })

  it('429 月度预算拒绝原样透传后端 detail（含预算数字），不合成限流秒数，上层判不可重试', async () => {
    const detail = '本月 token 用量已达上限（预算 100000），请联系管理员调整额度或下月再试。'
    // 即使响应带 Retry-After 也不得按限流合成/冷却：等几秒不会恢复预算
    errorResponse(429, async () => ({ detail }), { 'Retry-After': '17' })

    let caught: unknown
    try {
      await drain()
    } catch (error) {
      caught = error
    }

    expect(caught).toMatchObject({ status: 429, detail, retryAfterSeconds: null })
    expect((caught as Error).message).toBe(`HTTP 429: ${detail}`)
    // 上层分类口径：同月内重试同一请求结果不变，与 401/其它 4xx 一样不给重试按钮
    expect(describeConnectionFailure(caught)).toEqual({ message: detail, retryable: false })
  })

  it('429 普通限流 detail 仍合成既有限流提示（含 Retry-After 秒数），不透传后端文案', async () => {
    errorResponse(429, async () => ({ detail: '请求过于频繁，请在 17 秒后重试' }), { 'Retry-After': '17' })

    await expect(drain()).rejects.toThrow('HTTP 429: 请求过于频繁，请 17 秒后重试')
  })

  it('429 detail 只是近似预算文案（不含完整锚点）时不误判，仍合成限流提示', async () => {
    // 锚点要求「本月 token 用量已达上限」整段；缺 `token` 的近似说法不算预算拒绝
    errorResponse(429, async () => ({ detail: '本月用量已达上限，请稍后重试' }), { 'Retry-After': '17' })

    await expect(drain()).rejects.toThrow('HTTP 429: 请求过于频繁，请 17 秒后重试')
  })

  it('422 把具体超限字段带进错误信息', async () => {
    errorResponse(422, async () => ({
      detail: [
        {
          type: 'string_too_long',
          loc: ['body', 'messages', 0, 'content'],
          msg: 'String should have at most 32000 characters',
        },
      ],
    }))

    await expect(
      (async () => {
        for await (const _ of streamChat({ sessionId: SESSION_ID, model: null, reasoningEffort: null, messages: [], signal: NO_SIGNAL })) {
          // 消费掉
        }
      })(),
    ).rejects.toThrow('HTTP 422: messages.0.content: String should have at most 32000 characters')
  })

  it('总预算类错误（loc 只有 body）只展示 msg', async () => {
    errorResponse(422, async () => ({
      detail: [{ type: 'value_error', loc: ['body'], msg: '对话历史总长度 416000 字符超出上限 400000 字符' }],
    }))

    await expect(
      (async () => {
        for await (const _ of streamChat({ sessionId: SESSION_ID, model: null, reasoningEffort: null, messages: [], signal: NO_SIGNAL })) {
          // 消费掉
        }
      })(),
    ).rejects.toThrow('HTTP 422: 对话历史总长度 416000 字符超出上限 400000 字符')
  })

  it('detail 是字符串时直接用', async () => {
    errorResponse(502, async () => ({ detail: '上游不可用' }))

    await expect(
      (async () => {
        for await (const _ of streamChat({ sessionId: SESSION_ID, model: null, reasoningEffort: null, messages: [], signal: NO_SIGNAL })) {
          // 消费掉
        }
      })(),
    ).rejects.toThrow('HTTP 502: 上游不可用')
  })

  it('响应体不是 JSON（例如反代返回 HTML）时退回状态码', async () => {
    errorResponse(504, async () => {
      throw new SyntaxError('Unexpected token <')
    })

    await expect(
      (async () => {
        for await (const _ of streamChat({ sessionId: SESSION_ID, model: null, reasoningEffort: null, messages: [], signal: NO_SIGNAL })) {
          // 消费掉
        }
      })(),
    ).rejects.toThrow('HTTP 错误: 504')
  })
})

describe('内容类型与帧长度上限', () => {
  it('200 但不是事件流（反代错误页）时给出可定位的错误，而不是「回复不完整」', async () => {
    stubFetch({ body: bodyFrom(['<html>502 Bad Gateway</html>']), headers: { 'content-type': 'text/html' } })

    await expect(drain()).rejects.toThrow(/不是事件流/)
    await expect(drain()).rejects.toThrow(/content-type: text\/html/)
  })

  it('content-type 不对时先取消响应体再报错：不 cancel 的话后端会继续生成并计费', async () => {
    // 旧实现拿到 body 后直接 throw：body 既不读也不 cancel，连接一直开着，后端把整轮
    // 回答生成完（并计费），而用户这边早就看到报错、以为请求结束了。
    const cancel = vi.fn()
    stubFetch({
      body: openEndedBody(['<html>502 Bad Gateway</html>'], cancel),
      headers: { 'content-type': 'text/html' },
    })

    await expect(drain()).rejects.toThrow(/不是事件流/)
    expect(cancel).toHaveBeenCalledTimes(1)
  })

  it('取消响应体本身失败时仍然抛出原来的内容类型错误（清理不能盖住真正的原因）', async () => {
    stubFetch({
      body: new ReadableStream<Uint8Array>({
        start(controller) {
          controller.enqueue(encoder.encode('<html>502 Bad Gateway</html>'))
        },
        cancel: () => Promise.reject(new Error('cancel 失败')),
      }),
      headers: { 'content-type': 'text/html' },
    })

    await expect(drain()).rejects.toThrow(/不是事件流/)
  })

  it('没有 content-type 头时照常解析（有些代理不设它，误杀比漏判更糟）', async () => {
    const events = await collect([frame({ type: 'done' })])

    expect(events.at(-1)?.type).toBe('done')
  })

  it('content-type 带 charset 也认', async () => {
    stubFetch({ body: bodyFrom([frame({ type: 'done' })]), headers: { 'content-type': 'text/event-stream; charset=utf-8' } })

    expect((await collect([frame({ type: 'done' })])).length).toBeGreaterThan(0)
  })

  it('单个帧超过上限时停止读取并标成 damaged，已产出的内容照常保留', async () => {
    // 一帧 1M 字符且没有分隔符：继续读下去只会把标签页的内存吃光
    const huge = `data: ${'x'.repeat(MAX_FRAME_CHARS + 10)}`
    const events = await collect([frame({ type: 'content', delta: '前半段' }), huge])

    expect(events[0]).toMatchObject({ type: 'content', delta: '前半段' })
    const incomplete = events.at(-1)
    expect(incomplete?.type).toBe(TRANSPORT_INCOMPLETE)
    expect(incomplete?.damaged).toBe(true)
  })
})

describe('后台 run 灰度路径（响应头 run_id / 帧 seq / 续看）', () => {
  const frameWithId = (id: number, payload: object) => `id: ${id}\r\ndata: ${JSON.stringify(payload)}\r\n\r\n`

  it('响应头带 run_id 时立刻回调，帧 id 逐个上报为 seq', async () => {
    const fetchMock = stubFetch({
      body: bodyFrom([frameWithId(1, { type: 'content', delta: 'a' }), frameWithId(2, { type: 'done' })]),
      headers: { 'content-type': 'text/event-stream', 'x-chat-run-id': 'run_header1' },
    })
    const runIds: string[] = []
    const seqs: number[] = []
    for await (const _ of streamChat({
      sessionId: SESSION_ID,
      model: null,
      reasoningEffort: null,
      messages: [],
      onRunId: (id) => runIds.push(id),
      onSeq: (seq) => seqs.push(seq),
      signal: NO_SIGNAL,
    })) {
      // 只关心回调
    }
    expect(runIds).toEqual(['run_header1'])
    expect(seqs).toEqual([1, 2])
    expect(fetchMock).toHaveBeenCalledTimes(1)
  })

  it('没有该响应头时回调不触发（老服务端路径逐字不变）', async () => {
    stubFetch({ body: bodyFrom([frame({ type: 'done' })]) })
    const runIds: string[] = []
    for await (const _ of streamChat({
      sessionId: SESSION_ID,
      model: null,
      reasoningEffort: null,
      messages: [],
      onRunId: (id) => runIds.push(id),
      signal: NO_SIGNAL,
    })) {
      // 只关心回调
    }
    expect(runIds).toEqual([])
  })

  it('响应头处理完回调 onRunIdSettled：有 run id 时在 onRunId 之后，没有时也通知', async () => {
    stubFetch({
      body: bodyFrom([frame({ type: 'done' })]),
      headers: { 'content-type': 'text/event-stream', 'x-chat-run-id': 'run_settled1' },
    })
    const withId: string[] = []
    for await (const _ of streamChat({
      sessionId: SESSION_ID,
      model: null,
      reasoningEffort: null,
      messages: [],
      onRunId: (id) => withId.push(`id:${id}`),
      onRunIdSettled: () => withId.push('settled'),
      signal: NO_SIGNAL,
    })) {
      // 只关心回调顺序
    }
    expect(withId).toEqual(['id:run_settled1', 'settled'])

    stubFetch({ body: bodyFrom([frame({ type: 'done' })]) })
    const withoutId: string[] = []
    for await (const _ of streamChat({
      sessionId: SESSION_ID,
      model: null,
      reasoningEffort: null,
      messages: [],
      onRunIdSettled: () => withoutId.push('settled'),
      signal: NO_SIGNAL,
    })) {
      // 老服务端没有这个头，但「不会再有 onRunId」这件事仍要通知
    }
    expect(withoutId).toEqual(['settled'])
  })

  it('续跑带 approvals 时上行 run_id；普通请求不带', async () => {
    const fetchMock = stubFetch({ body: bodyFrom([frame({ type: 'done' })]) })
    const bodies: Array<Record<string, unknown>> = []
    fetchMock.mockImplementation(async (_url: string, init: StubFetchInit) => {
      bodies.push(JSON.parse(init.body) as Record<string, unknown>)
      return {
        ok: true,
        status: 200,
        body: bodyFrom([frame({ type: 'done' })]),
        headers: { get: (name: string) => (name === 'content-type' ? 'text/event-stream' : '') },
        json: async () => ({}),
      }
    })

    for await (const _ of streamChat({
      sessionId: SESSION_ID,
      model: null,
      reasoningEffort: null,
      messages: [],
      approvals: { c1: true },
      approvalToken: 'tok',
      runId: 'run_bind1',
      signal: NO_SIGNAL,
    })) {
      // 只关心请求体
    }
    for await (const _ of streamChat({
      sessionId: SESSION_ID,
      model: null,
      reasoningEffort: null,
      messages: [],
      runId: 'run_bind1',
      signal: NO_SIGNAL,
    })) {
      // 只关心请求体
    }
    expect(bodies[0]).toMatchObject({ run_id: 'run_bind1' })
    expect(bodies[1]).not.toHaveProperty('run_id')
  })

  it('streamRunEvents 按 seq 去重并按 after_seq 请求：重复帧不下发', async () => {
    const fetchMock = stubFetch({
      body: bodyFrom([
        frameWithId(2, { type: 'content', delta: 'a' }),
        frameWithId(2, { type: 'content', delta: 'a-重复' }),
        frameWithId(3, { type: 'done' }),
      ]),
      headers: { 'content-type': 'text/event-stream' },
    })
    const seqs: number[] = []
    const types: string[] = []
    for await (const event of streamRunEvents('run_follow1', 1, {
      signal: NO_SIGNAL,
      onSeq: (seq) => seqs.push(seq),
    })) {
      types.push(event.type)
    }
    expect(types).toEqual(['content', 'done'])
    expect(seqs).toEqual([2, 3])
    expect(String(fetchMock.mock.calls[0]?.[0])).toContain('/api/chat/runs/run_follow1/events?after_seq=1')
  })

  it('streamRunEvents 段尾停在审批（无 done）时干净结束、不合成 transport_incomplete', async () => {
    stubFetch({
      body: bodyFrom([frameWithId(1, { type: 'approval_required', tool_calls: [], approval_token: 'tok' })]),
      headers: { 'content-type': 'text/event-stream' },
    })
    const types: string[] = []
    for await (const event of streamRunEvents('run_follow2', 0, { signal: NO_SIGNAL })) {
      types.push(event.type)
    }
    expect(types).toEqual(['approval_required'])
  })

  it('cancelChatRun 向取消端点 POST 并回快照（已受理语义在快照里）', async () => {
    const fetchMock = stubFetch({
      json: async () => ({
        run_id: 'run_cancel1',
        state: 'running',
        segment_no: 1,
        last_seq: 3,
        cancel_requested: true,
        error_code: null,
      }),
    })

    const snapshot = await cancelChatRun('run_cancel1')

    expect(String(fetchMock.mock.calls[0]?.[0])).toContain('/api/chat/runs/run_cancel1/cancel')
    expect(fetchMock.mock.calls[0]?.[1]).toMatchObject({ method: 'POST' })
    expect(snapshot).toMatchObject({ state: 'running', cancel_requested: true })
  })

  it('cancelChatRun 失败（非 2xx / 断网）回 null，不把停止动作变成抛错', async () => {
    stubFetch({ ok: false, status: 404 })
    await expect(cancelChatRun('run_missing')).resolves.toBeNull()

    vi.stubGlobal(
      'fetch',
      vi.fn(async () => {
        throw new Error('network down')
      }),
    )
    await expect(cancelChatRun('run_cancel1')).resolves.toBeNull()
  })

  it('cancelChatRun 请求挂住：到点中止并回 null，不让停止动作被这条 POST 挟持', async () => {
    // 只有请求 reject 才会走到 catch；连接半开 / LB 黑洞时 fetch 永远不返回，
    // 没有上界的话调用方会一直等在这里，断本地跟随那一步永远轮不到。
    vi.useFakeTimers()
    try {
      const fetchMock = vi.fn(
        (_url: string, init: { signal?: AbortSignal }) =>
          new Promise((_resolve, reject) => {
            const signal = init.signal
            if (!signal) return
            // connectGuard 用 TimeoutError 中止，这里原样把理由交给 fetch 的拒绝路径
            if (signal.aborted) {
              reject(signal.reason)
              return
            }
            signal.addEventListener('abort', () => reject(signal.reason), { once: true })
          }),
      )
      vi.stubGlobal('fetch', fetchMock)

      let settled = false
      const outcome = cancelChatRun('run_stuck1').then((snapshot) => {
        settled = true
        return snapshot
      })

      await vi.advanceTimersByTimeAsync(CANCEL_REQUEST_TIMEOUT_MS - 1)
      expect(settled).toBe(false)

      await vi.advanceTimersByTimeAsync(2)
      await expect(outcome).resolves.toBeNull()
    } finally {
      vi.useRealTimers()
    }
  })
})
