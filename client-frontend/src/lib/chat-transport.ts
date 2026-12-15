/**
 * 对话传输层（R-4 拆分之一）。
 *
 * 变化理由：wire protocol。这里不碰内存状态、不碰 IndexedDB，只负责
 * 「把一轮对话发出去，把事件流读回来」。改动前这些与 run 状态机、持久化、
 * 会话列表通知全挤在 `chat-runs.ts` 一个 368 行文件里。
 */

import { TRANSPORT_INCOMPLETE, type ChatEvent, type TransportIncompleteEvent } from '../types';
import { apiFetch, readErrorDetail } from './api';
import type { ContextToolCall } from './chat-persistence';
import { ChatRequestError, isMonthlyBudgetDetail } from './chat-request-error';
import { parseRetryAfterSeconds } from './retry-after';
import { isSessionIdSendable } from './session-id';

/**
 * 行终止符。
 *
 * 三种行尾规范都要求接受：CRLF、单独 LF、单独 CR（WHATWG HTML「server-sent events」）。
 * 只写 `\r?\n` 时，一个只发 CR 的服务端/中间层会让整条流一个事件都产不出，最后报
 * 「回复可能不完整」——症状与「模型没回答」完全一样，排查方向直接被带偏。
 *
 * 分帧不再用「帧分隔符」正则：规范里空行 = 两个连续的行终止符，每个都可以是
 * CRLF / LF / CR，一共 9 种组合（`\r\n\n`、`\n\r\n`、`\r\r\n`、`\r\n\r`…）。枚举
 * 组合的正则（旧实现是 `/\r\n\r\n|\n\n|\r\r/`）只能覆盖其中 3 种，漏掉的那种会让
 * 整条流一个事件都产不出——同样是「回复可能不完整」，同样是排查方向被带偏。
 * 改成按行切分后，规则退化成「遇到空行即一帧」，不需要再枚举任何一种组合。
 */
const LINE_SEPARATOR = /\r\n|\n|\r/;
const DATA_PREFIX = 'data:';

/**
 * 等响应头的上界。
 *
 * 空闲看门狗（`IDLE_TIMEOUT_MS`）只管拿到 `response.body` **之后**的静默：从请求发出
 * 到响应头回来这一跳此前没有任何超时——反代建连挂住、上游 TCP 半开、云 LB 黑洞时，
 * 前端会永远停在「生成中」，用户除了手动点停止没有任何出路，而这时他连「模型在想」
 * 还是「卡死了」都分不出来。
 *
 * 30s 宽于正常最慢的情形（反代排队 + 上游首包；sse-starlette 一旦开始响应就立刻回
 * 响应头），又明显短于用户的耐心。比空闲看门狗短是有意的：这一跳本不该连一个字节
 * 都没有。
 */
export const PRE_HEADER_TIMEOUT_MS = 30_000;

/**
 * 空闲看门狗阈值：连续这么久没收到**任何字节**就认定连接已半开。
 *
 * 依据：sse-starlette 默认每 15s 发一条 `: ping` 注释帧，活着的连接不会真的静默
 * 这么久（注释帧同样是字节，同样喂狗）；反过来，断网无 FIN 或上游卡死时，用户
 * 不该对着「生成中」干等——到点中止请求并按不完整收尾。
 */
export const IDLE_TIMEOUT_MS = 60_000;

/**
 * 单个 SSE 帧的缓冲上限（单位：UTF-16 码元，即 `String.prototype.length`）。
 *
 * 叫 CHARS 而不是 BYTES：比较的是 `buffer.length`，不是真实字节数（一个中文码点约
 * 占 3 字节，声明的数值与字节上限差三倍，将来有人按名字去调这个数就会调错）。
 *
 * 我们的事件都很小（增量文本、工具入参、用量），一帧到不了这个量级。没有上限时，
 * 一个只发字节不发 `\n\n` 的坏上游（或被中间层改写的响应）会让 `buffer` 无界增长，
 * 直到把标签页的内存吃光——用户看到的是浏览器卡死而不是「请求失败」。超限按
 * 「丢帧」处理：结束读取、标成 damaged，已有的内容照常显示。
 */
export const MAX_FRAME_CHARS = 1_000_000;

/**
 * 事件流的内容类型校验。
 *
 * 拿到 200 不代表拿到的是事件流：反向代理的错误页、网关的登录跳转都是 200 + HTML。
 * 此时按帧解析只会一个事件都产不出，最后报「回复不完整」——用户在前后端都找不到原因。
 * 只在响应**带了** content-type 时判断（有些代理不设或设成 application/octet-stream），
 * 免得把本来能用的流误杀。
 *
 * 不匹配时必须先 cancel 响应体再抛：只 throw 的话 body 既不读也不取消，浏览器会一直
 * 把这条连接留着、后端继续生成并计费，而用户这边已经看到报错、以为请求结束了。
 * cancel 的报错吞掉是刻意的：清理动作不能盖住真正要抛的那个错误。
 */
async function assertEventStreamContentType(response: Response): Promise<void> {
  const contentType = response.headers.get('content-type');
  if (!contentType) return;
  if (contentType.toLowerCase().includes('text/event-stream')) return;

  try {
    await response.body?.cancel();
  } catch {
    /* 清理期的报错没有信息量 */
  }

  throw new Error(
    `接口返回的不是事件流（content-type: ${contentType}），可能被反向代理改写。请检查 /api 是否被转发到后端。`,
  );
}

export interface StreamChatParams {
  /**
   * 当前会话的客户端标识（`sess_<...>`）。
   *
   * 服务端靠它定位「这个会话的机器」：隔离执行环境是每会话一台，而机器是服务端独有
   * 的资源，请求里没有它，沙箱工具就只能回「当前会话缺少会话标识」。它不是身份——
   * 身份来自 cookie，作用域由服务端按 `(user_id, session_id)` 解析。
   *
   * 形状不合法的 id（见 `session-id.ts`）不会被发出去：服务端一旦拒绝它是请求级 422。
   */
  sessionId: string;
  model: string | null;
  reasoningEffort: string | null;
  messages: Array<{
    role: string;
    content: string;
    /** 用户消息引用的附件 id（服务端按 (id, user_id) 校验并读原件）。 */
    attachments?: Array<{ id: string }>;
    tool_calls?: ContextToolCall[];
  }>;
  /**
   * 上一轮的真实用量锚点（可选）。服务端拿它把上下文预算从「估算整份历史」缩成
   * 「真值 + 估算新增消息」。没有（首轮、或上游没回用量）就不发这个字段。
   */
  contextAnchor?: { messageIndex: number; contextTokens: number } | null;
  /**
   * 当前已知同步 head（用户级，sync 引擎 pull 游标的数字部分）。灰度开关在服务端
   * 关闭时它被忽略、仍走 messages 回放；开启且与服务端 head 相等时服务端改用其
   * sync 副本重建历史。只透传、不改变发送形状：messages 仍照常全量发送（回落路径
   * 与服务端兼容校验都要它），本批不改客户端的回放逻辑。
   */
  syncHead?: number | null;
  /**
   * 本会话授予的权限键。总是发送（空数组也是有效值）：
   * - `null`/缺省表示「客户端没选择」，服务端会退回默认只读+联网；
   * - `[]` 表示用户明确不预先授权任何能力，连只读工具也会先询问。
   */
  permissions?: string[] | null;
  /**
   * 审批决定（`tool_call_id` → 是否批准）。只在续跑被拦下的工具调用时带上。
   *
   * 缺失的决定由服务端按**拒绝**处理——所以这里只发用户真的点过的那些。
   */
  approvals?: Record<string, boolean> | null;
  /**
   * 拒绝理由（`tool_call_id` → 理由）。只在续跑且确有被拒理由时带上，线上字段名
   * `approval_reasons`；只服务于被拒条目（组装时已过滤，见 `approval-resume.ts`）。
   */
  approvalReasons?: Record<string, string> | null;
  /** 审批回执：原样带回 `approval_required` 事件里的 `approval_token`。 */
  approvalToken?: string | null;
  /**
   * 续跑绑定的服务端 run 标识：只在带着审批决定时才上行（灰度路径据此找等待中的行）；
   * 不带时服务端回退到该用户唯一的在途行（老客户端未发版期间的兼容口径）。
   */
  runId?: string | null;
  /**
   * 响应头 `X-Chat-Run-Id` 的回调：灰度路径每轮都会带，调用方据此把 run 标识写进会话状态，
   * 刷新后凭它续看。开关关闭时老服务端没有这个头，回调不触发。
   */
  onRunId?: (runId: string) => void;
  /**
   * 响应头已处理完（有没有 `X-Chat-Run-Id` 都会调一次）：调用方据此知道不会再收到
   * `onRunId` 了。停止键靠它区分「run id 还在路上」与「老路径根本没有 run id」。
   */
  onRunIdSettled?: () => void;
  /** 每帧 `id: <seq>` 的回调：游标推进的唯一信号（持续化层据此落 lastSeq）。无 id 的老帧不触发。 */
  onSeq?: (seq: number) => void;
  signal: AbortSignal;
}

type ParseErrorHandler = (error: unknown, payload: string) => void;

/**
 * 载荷形状校验。
 *
 * `JSON.parse(...) as ChatEvent` 是零运行时保证的断言：`data: null` 满足
 * `!== undefined` 被原样 yield，紧接着 `event.type` 抛 TypeError，整条流断在用户
 * 眼前的「请求失败: Cannot read properties of null」。这里只要求「对象 + type 是
 * 字符串」，不枚举具体类型：服务端将来新增事件类型时按未知事件忽略（chat-store
 * 的 default 分支），不因为版本错位就把连接判死。
 */
function isChatEventShape(value: unknown): value is ChatEvent {
  if (typeof value !== 'object' || value === null || Array.isArray(value)) return false;
  return typeof (value as { type?: unknown }).type === 'string';
}

/**
 * 解析一个 SSE 帧。
 *
 * 按规范一个帧内可以有多行 `data:`，它们要用换行拼接后再整体解析。
 */
function parseFrame(frame: string, onParseError: ParseErrorHandler): ChatEvent | undefined {
  if (!frame.trim()) return undefined;

  const dataLines: string[] = [];
  for (const line of frame.split(LINE_SEPARATOR)) {
    if (line.startsWith(DATA_PREFIX)) dataLines.push(line.slice(DATA_PREFIX.length).trimStart());
  }
  if (dataLines.length === 0) return undefined;

  const payload = dataLines.join('\n');
  if (!payload) return undefined;

  let parsed: unknown;
  try {
    parsed = JSON.parse(payload);
  } catch (error) {
    // 丢掉一帧意味着用户会看到一段内容缺口，必须让调用方知道
    onParseError(error, payload);
    return undefined;
  }

  if (!isChatEventShape(parsed)) {
    // 与解析失败同等对待：内容已经缺了一块，而且下一行 `event.type` 会直接抛错
    onParseError(new Error('SSE 载荷不是事件对象'), payload);
    return undefined;
  }
  return parsed;
}

/**
 * 从缓冲区里切出所有**完整的**行，返回切剩的残片。
 *
 * 按行切分而不是用「帧分隔符」正则，是为了让「空行 = 一帧」成为唯一规则（见
 * `LINE_SEPARATOR` 的注释：9 种行尾组合枚举不全就会整条流产不出事件）。
 *
 * 缓冲区以单个 CR 结尾时**不**当场认成行终止：下一片可能以 LF 开头，先切就会把一个
 * CRLF 拆成「行结束 + 空行」，凭空多出一个帧边界。
 */
function takeLines(buffer: string): { lines: string[]; rest: string } {
  const lines: string[] = [];
  let start = 0;
  let index = 0;

  while (index < buffer.length) {
    const char = buffer[index];

    if (char === '\n') {
      lines.push(buffer.slice(start, index));
      index += 1;
      start = index;
      continue;
    }

    if (char === '\r') {
      // CRLF 可能跨分片：末尾这个 CR 要等下一片才能判断它是单独 CR 还是 CRLF 的前半
      if (index + 1 === buffer.length) break;
      lines.push(buffer.slice(start, index));
      index += buffer[index + 1] === '\n' ? 2 : 1;
      start = index;
      continue;
    }

    index += 1;
  }

  return { lines, rest: buffer.slice(start) };
}

/**
 * 读事件流：分帧 → 产出事件。
 *
 * 三件事保证「读不完也不会挂着」：
 *   - 每次 read 之前重新计时，因此收到任何字节（含心跳注释帧）都重置空闲看门狗；
 *   - 流结束时 flush 一次 decoder：截断在多字节序列中间的半个字不会被静默吞掉；
 *   - 提前退出（调用方 break / 循环体抛错 / 空闲超时）时 cancel 响应体——只
 *     releaseLock 不会关闭底层连接，浏览器会继续收，后端也会继续生成并计费。
 */
async function* parseEventStream(
  body: ReadableStream<Uint8Array>,
  onParseError: ParseErrorHandler,
  onFrameId?: (id: string) => void,
): AsyncGenerator<ChatEvent> {
  const reader = body.getReader();
  const decoder = new TextDecoder('utf-8');
  let buffer = '';
  let reachedEnd = false;
  let idleTimedOut = false;
  let frameTooLarge = false;

  // 正在攒的这一帧：按行攒、遇到空行收尾。用行数组而不是整段字符串，是因为「帧结束」
  // 的唯一判据是**空行**（9 种行尾组合都归结到这一条），字符串拼接无法表达这个边界。
  let frameLines: string[] = [];
  let frameChars = 0;

  let idleTimer: ReturnType<typeof setTimeout> | null = null;
  const clearIdleTimer = () => {
    if (idleTimer !== null) clearTimeout(idleTimer);
    idleTimer = null;
  };

  try {
    while (true) {
      // 看门狗与 read 竞速：signal 触发 abort 时 read 自己会 reject，但「半开连接」
      // 什么都不会发生——必须由我们把这次等待切开。计时器只在等 read 的这段时间
      // 里走：数据一到就停表，消费者处理（yield 之后）不该被算成空闲。
      let fireIdle: (() => void) | null = null;
      const idleSignal = new Promise<void>((resolve) => {
        fireIdle = resolve;
      });
      idleTimer = setTimeout(() => fireIdle?.(), IDLE_TIMEOUT_MS);

      const read = await Promise.race([
        reader.read().then((result) => ({ idle: false as const, result })),
        idleSignal.then(() => ({ idle: true as const })),
      ]);
      clearIdleTimer();

      if (read.idle) {
        idleTimedOut = true;
        break;
      }

      const { done, value } = read.result;
      if (done) {
        reachedEnd = true;
        break;
      }

      buffer += decoder.decode(value, { stream: true });

      // 只切「完整的行」：残片（含末尾孤零零的 CR）留到下一轮，跨分片的行尾不会被撕开
      const { lines, rest } = takeLines(buffer);
      buffer = rest;

      for (const line of lines) {
        if (line.length > 0) {
          frameLines.push(line);
          frameChars += line.length + 1;
          continue;
        }

        // 空行 = 一帧结束（WHATWG：空行就是两个连续的行终止符，随便哪种组合）
        if (frameLines.length > 0) {
          // SSE 的 `id:` 行是续看游标的信号（后台 run 路径每帧都带）：在 yield 本帧事件之前
          // 先报给调用方，保证「事件已应用」与「游标已推进」不会被拆到两轮回调里乱序。
          const idLine = frameLines.find((line) => line.startsWith('id:'));
          if (idLine && onFrameId) onFrameId(idLine.slice('id:'.length).trim());
          const event = parseFrame(frameLines.join('\n'), onParseError);
          frameLines = [];
          frameChars = 0;
          if (event !== undefined) yield event;
        }
      }

      if (frameChars + buffer.length > MAX_FRAME_CHARS) {
        // 只发字节不发空行的坏上游：继续读下去只会把内存吃光，已有的内容照常交出去
        frameTooLarge = true;
        onParseError(new Error(`单个 SSE 帧超过 ${MAX_FRAME_CHARS} 个字符`), '');
        break;
      }
    }

    if (!idleTimedOut && !frameTooLarge) {
      // 流结束：flush 掉 decoder 里可能残留的半个多字节序列，它变成 U+FFFD 交给
      // 解析器诊断，而不是无声消失（缓冲区也可能还剩没以空行收尾的最后一帧）。
      buffer += decoder.decode();
      // 攒了一半的行要接上残片一起解析：残片里可能只有那个被扣下的孤立 CR，
      // 直接丢掉就把这一帧的最后一行连同整帧一起丢了。
      const tailText = frameLines.length > 0 ? `${frameLines.join('\n')}\n${buffer}` : buffer;
      const tailIdLine = tailText.split(LINE_SEPARATOR).find((line) => line.startsWith('id:'));
      if (tailIdLine && onFrameId) onFrameId(tailIdLine.slice('id:'.length).trim());
      const tail = parseFrame(tailText, onParseError);
      if (tail !== undefined) yield tail;
    }
  } finally {
    clearIdleTimer();
    if (!reachedEnd) {
      // cancel 会取消响应体，浏览器据此关闭连接、服务端停止生成。读完整条流时不必
      // 再 cancel；已被 abort 的流上 cancel 会以 AbortError reject，吞掉是刻意的：
      // 该上抛的异常已经在栈上，清理动作不能把它盖住。
      try {
        await reader.cancel();
      } catch {
        /* 清理期的报错没有信息量 */
      }
    }
    reader.releaseLock();
  }
}

/**
 * 把失败响应翻译成给用户看的错误。
 *
 * 429 单独处理：限流是**有恢复时间**的失败，用户需要知道等多久（后端在
 * `Retry-After` 里给了秒数），而不是一句「HTTP 错误: 429」。
 *
 * 例外是月度预算拒绝（后端同样走 429）：等几秒不会恢复，必须原样透传后端
 * detail 并留空 `Retry-After` 秒数，否则会被合成成限流提示、上层还会换算出
 * 冷却时刻。判别锚点见 `chat-request-error.ts` 的 `MONTHLY_BUDGET_DETAIL_ANCHOR`。
 */
async function requestError(response: Response): Promise<ChatRequestError> {
  if (response.status === 429) {
    const detail = await readErrorDetail(response);
    if (isMonthlyBudgetDetail(detail)) {
      return new ChatRequestError(response.status, detail);
    }
    const seconds = parseRetryAfterSeconds(response.headers.get('Retry-After'));
    const message =
      seconds === null ? '请求过于频繁，请稍后重试' : `请求过于频繁，请 ${seconds} 秒后重试`;
    return new ChatRequestError(response.status, message, seconds);
  }

  const detail = await readErrorDetail(response);
  return new ChatRequestError(response.status, detail);
}

/**
 * 发起一轮对话并产出事件流。
 *
 * 产出服务端事件原样，外加一个客户端合成的 `transport_incomplete`（若缺少 `done`）。
 */
export async function* streamChat({
  sessionId,
  model,
  reasoningEffort,
  messages,
  contextAnchor = null,
  syncHead = null,
  permissions = null,
  approvals = null,
  approvalReasons = null,
  approvalToken = null,
  runId = null,
  onRunId,
  onRunIdSettled,
  onSeq,
  signal,
}: StreamChatParams): AsyncGenerator<ChatEvent> {
  // 走 apiFetch：带上 cookie，并在会话过期（401）时通知全局退回登录页。
  // `timeoutMs` 只管「等响应头」这一跳：响应头一到 apiFetch 就停表，之后的静默由
  // parseEventStream 的空闲看门狗负责。两者都要带上 signal，不然用户点停止时
  // 这一跳停不下来（apiFetch 会把两条中止路径合成一条）。
  const response = await apiFetch('/api/chat', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({
      model,
      reasoning_effort: reasoningEffort,
      messages,
      // 会话标识：不合法的 id 宁可不带，也不能让整轮对话因服务端 422 失败
      ...(isSessionIdSendable(sessionId) ? { session_id: sessionId } : {}),
      // 同步 head：只有非负整数才上行；读不到（游标还没加载回来）就不带，
      // 服务端按缺失处理走回放。开关关时后端忽略它；还没声明本字段的老服务端
      // 收到未声明字段按 pydantic 默认口径忽略，不会因此 422。
      ...(syncHead !== null && syncHead !== undefined && Number.isSafeInteger(syncHead) && syncHead >= 0
        ? { sync_head: syncHead }
        : {}),
      // 线上字段名用 snake_case：与 messages / reasoning_effort 保持一致
      ...(contextAnchor
        ? {
            context_anchor: {
              message_index: contextAnchor.messageIndex,
              context_tokens: contextAnchor.contextTokens,
            },
          }
        : {}),
      // 权限：总是显式发送当前会话的选择（含空数组）。`undefined/null` 与 `[]` 语义不同，
      // 前者交给服务端默认值，后者是「什么都不预先授权」。
      ...(permissions !== null && permissions !== undefined ? { permissions } : {}),
      // 审批续跑：只有真的带着决定时才出现这个字段。空对象也要省掉——
      // 服务端会把它当成「有审批决定」，进而去找对应的工具调用。
      ...(approvals && Object.keys(approvals).length > 0 ? { approvals } : {}),
      // 拒绝理由只随续跑走，且确实有条目时才出现：空对象没有意义，
      // 服务端那边也只会对被拒条目取用（批准条目的 reason 一律忽略）
      ...(approvals &&
      Object.keys(approvals).length > 0 &&
      approvalReasons &&
      Object.keys(approvalReasons).length > 0
        ? { approval_reasons: approvalReasons }
        : {}),
      // 只有带审批决定时才需要回执：普通请求带上它没有意义
      ...(approvals && Object.keys(approvals).length > 0 && approvalToken ? { approval_token: approvalToken } : {}),
      // run 绑定只在续跑时上行：普通新请求带旧 run_id 没有语义（服务端建新行时不认领）
      ...(approvals && Object.keys(approvals).length > 0 && runId ? { run_id: runId } : {}),
    }),
    signal,
    timeoutMs: PRE_HEADER_TIMEOUT_MS,
  });

  if (!response.ok) {
    throw await requestError(response);
  }
  if (!response.body) {
    throw new Error('响应没有可读的流式主体');
  }
  await assertEventStreamContentType(response);

  // 后台 run 标识走响应头（灰度路径）：拿到就立刻回填给编排层，之后落库都带上它。
  // 开关关闭时老服务端没有这个头，回调不触发、行为与从前一致。必须在读第一帧之前报，
  // 保证 saveProgress 写下的记录里 run_id 与首批内容配对。
  const headerRunId = response.headers.get('x-chat-run-id');
  if (headerRunId) onRunId?.(headerRunId);
  // 头处理完就通知一次：此后不会再有 onRunId（有的话已经在上面的同步调用里报过）。
  onRunIdSettled?.();

  let sawTerminal = false;
  let damaged = false;

  for await (const event of parseEventStream(
    response.body,
    (error, payload) => {
      // 丢掉一帧意味着用户会看到一段内容缺口，必须留下可诊断的痕迹
      damaged = true;
      console.error('SSE JSON 解析错误:', error, '原始数据:', payload);
    },
    // 帧 id（seq）转发：灰度路径每帧都带，老服务端没有 id 行时不触发。游标只进不退
    // 由调用方（store）保证，这里只做数值化。
    onSeq
      ? (id) => {
          const seq = Number(id);
          if (Number.isFinite(seq)) onSeq(seq);
        }
      : undefined,
  )) {
    // `done` 与 `error` 都是契约里的合法终止事件
    if (event.type === 'done' || event.type === 'error') sawTerminal = true;
    yield event;
  }

  // 没干净结束、或中途丢过帧（即使后文补上了 done）都要告知：
  // 后者是静默的内容缺损，不报就是让用户在不知情的情况下读到残缺回复。
  if (!sawTerminal || damaged) {
    const incomplete: TransportIncompleteEvent = { type: TRANSPORT_INCOMPLETE, damaged };
    yield incomplete;
  }
}

// ---------------------------------------------------------------------
// 后台 run 续看（灰度路径）：快照 + 跟随流
// ---------------------------------------------------------------------

/** run 快照里前端需要的最小投影（完整形状在后端 `RunSnapshotResponse`）。 */
export interface ChatRunSnapshot {
  run_id: string;
  state: string;
  segment_no: number;
  last_seq: number;
  /** 取消已受理（状态仍在途、`cancel_requested` 为真）：run 将收尾，不承诺在跑工具立即停。 */
  cancel_requested?: boolean;
  error_code?: string | null;
}

/**
 * 取 run 快照：404（开关关闭 / 不属于当前账号 / 不存在）与任何读失败都回 null——
 * 续看是「能续则续」的增强路径，失败时保持现行半截显示口径，不把恢复尝试变成新错误。
 */
export async function fetchChatRunSnapshot(runId: string, signal?: AbortSignal): Promise<ChatRunSnapshot | null> {
  try {
    const response = await apiFetch(`/api/chat/runs/${encodeURIComponent(runId)}`, { signal });
    if (!response.ok) return null;
    return (await response.json()) as ChatRunSnapshot;
  } catch {
    return null;
  }
}

/**
 * 取消请求的上界。
 *
 * 正常一次 POST 远用不了这么久；但这一跳不设上界时，连接半开 / LB 黑洞会让
 * `stopChatRun` 一直等它，永远走不到断本地跟随那一步——停止键就被这条请求挟持了。
 * 5s 足够宽于正常取消，又短到用户感觉不到等待。
 */
export const CANCEL_REQUEST_TIMEOUT_MS = 5_000;

/**
 * 请求取消一个后台 run：`POST /api/chat/runs/{id}/cancel`，回快照。
 *
 * 这是「已受理」的确认而不是「已停下」的承诺：快照 state 仍在途、`cancel_requested=true`
 * 就是受理完成（执行器在分片检查点收尾）；已终态时回当前状态快照（幂等）。任何失败
 * （含超时）都回 null——停止动作先调它再断本地跟随时，调不通也得让用户能停下观看
 * （服务端 run 的命运归 DB 里的取消意图，不归这一条请求的成败），日志口径在调用方。
 */
export async function cancelChatRun(runId: string): Promise<ChatRunSnapshot | null> {
  try {
    const response = await apiFetch(`/api/chat/runs/${encodeURIComponent(runId)}/cancel`, {
      method: 'POST',
      timeoutMs: CANCEL_REQUEST_TIMEOUT_MS,
    });
    if (!response.ok) return null;
    return (await response.json()) as ChatRunSnapshot;
  } catch {
    return null;
  }
}

export interface StreamRunEventsParams {
  signal: AbortSignal;
  /** 每接受一帧（seq 大于已见游标）时报一次，调用方据此推进并落库游标。 */
  onSeq?: (seq: number) => void;
}

/**
 * 跟随一条后台 run 的事件流：先回放 `afterSeq` 之后的存量、再续看，直到服务端收尾
 * （终态回放完，或停在审批等待段尾）才正常返回。与 `streamChat` 的分工：
 *
 * - 不合成 `transport_incomplete`：段尾停在 `waiting_approval` 是合法收尾，合成它会把
 *   「等审批」误报成「不完整」；真丢帧靠解析错误日志与 seq 跳变由调用方判断；
 * - 按帧 `id`（seq）去重：服务端保证不重，但重连时调用方若给小了游标会重放已见区间，
 *   增量型事件（content delta）不幂等，必须在入口按 `seq <= 已见` 直接丢弃（设计 §4.2）；
 * - 游标过期（410）抛 `ChatRequestError` 由调用方处理（放弃回放、保持已落库内容）。
 */
export async function* streamRunEvents(
  runId: string,
  afterSeq: number,
  { signal, onSeq }: StreamRunEventsParams,
): AsyncGenerator<ChatEvent> {
  const response = await apiFetch(`/api/chat/runs/${encodeURIComponent(runId)}/events?after_seq=${afterSeq}`, {
    signal,
    timeoutMs: PRE_HEADER_TIMEOUT_MS,
  });

  if (!response.ok) {
    throw await requestError(response);
  }
  if (!response.body) {
    throw new Error('响应没有可读的流式主体');
  }
  await assertEventStreamContentType(response);

  let lastSeen = afterSeq;
  let frameSeq: number | null = null;

  for await (const event of parseEventStream(
    response.body,
    (error, payload) => {
      console.error('run 事件流 JSON 解析错误:', error, '原始数据:', payload);
    },
    (id) => {
      const seq = Number(id);
      frameSeq = Number.isFinite(seq) ? seq : null;
    },
  )) {
    if (frameSeq !== null) {
      const seq = frameSeq;
      frameSeq = null;
      if (seq <= lastSeen) continue;
      lastSeen = seq;
      onSeq?.(seq);
    }
    yield event;
  }
}
