/**
 * 审批卡参数怎么展示：纯函数层（与 `approval-focus.ts` 同一抽法）。
 *
 * 卡片测试跑在 node 环境、没有 DOM，能钉住的只有「给定工具名 + 入参文本，
 * 展示视图是什么」。分三种视图的理由是**这三种入参的「后果」藏在不同的字段里**：
 *
 * - `sandbox_exec`：要执行的是 `command`，而它只是 args 里的一个字段。埋在一整段
 *   JSON 里，用户得先找 `command` 再读——找到之前就已经点批准了。所以命令单独成块。
 * - `sandbox_write_file`：`path` 决定写到哪、`content` 决定写什么。整份文件内容
 *   铺满卡片既看不清边界（长文件把卡片撑出视口），也没有必要——用户要核对的是
 *   「写哪个文件、大概写什么？」，首行 + 总字符数能回答前半，写坏了能从首行看出来路。
 * - 其余工具：维持原样，美化 JSON 优先，解析不了原样给出（模型生成的原始产物）。
 */

/** 命令块最多展示的字符数；超出的在视图里报省略数，由卡片渲染省略提示。 */
export const APPROVAL_COMMAND_MAX_CHARS = 2000;

/** 写文件内容摘要里首行最多展示的字符数；单行本身超长（压缩 JSON 之类）时截断。 */
export const APPROVAL_FIRST_LINE_MAX_CHARS = 300;

export type ApprovalArgsView =
  | {
      kind: 'command';
      /** 命令原文（已截断到 `APPROVAL_COMMAND_MAX_CHARS`），多行命令保留换行。 */
      command: string;
      truncated: boolean;
      /** 被截掉的字符数；未截断时为 0。 */
      omittedChars: number;
      /** `command` 之外的其余字段（美化 JSON），没有时为 null。 */
      extraText: string | null;
    }
  | {
      kind: 'write_file';
      /** 目标路径，单独成行展示。 */
      path: string;
      /** 内容首行（超长时已截断并带省略号），只显示这一行。 */
      firstLine: string;
      /** 内容总字符数（含换行），摘要用。 */
      contentChars: number;
      /** 内容不止一行（或首行被截断）时为 true，卡片据此提示「仅显示首行」。 */
      hasMore: boolean;
      /** `path`/`content` 之外的其余字段（美化 JSON），没有时为 null。 */
      extraText: string | null;
    }
  | { kind: 'json'; text: string };

/** 参数展示：美化过的 JSON 优先，解析不了就原样给出（它是模型生成的原始产物）。 */
function prettyArgs(argsText: string): string {
  const trimmed = argsText.trim();
  if (!trimmed || trimmed === '{}') return '（无参数）';
  try {
    return JSON.stringify(JSON.parse(trimmed), null, 2);
  } catch {
    return trimmed;
  }
}

/** 把对象里除指定键之外的字段美化成 JSON；没有多余字段时为 null。 */
function extraArgsText(args: Record<string, unknown>, exclude: readonly string[]): string | null {
  const rest: Record<string, unknown> = {};
  for (const [key, value] of Object.entries(args)) {
    if (!exclude.includes(key)) rest[key] = value;
  }
  return Object.keys(rest).length > 0 ? JSON.stringify(rest, null, 2) : null;
}

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === 'object' && value !== null && !Array.isArray(value);
}

/**
 * 把一次调用的参数文本翻成卡片的展示视图。
 *
 * 只在字段形状对得上时走分渲染（`command` 必须是字符串、写文件必须同时有字符串
 * `path` 与 `content`）：形状不对就回 JSON 视图——审批卡最不能做的事是把入参
 * 藏起来，只给看不懂的摘要。解析失败、非对象入参一律回落 JSON 视图原样显示。
 */
export function describeApprovalArgs(toolName: string, argsText: string): ApprovalArgsView {
  let parsed: unknown;
  try {
    parsed = JSON.parse(argsText.trim());
  } catch {
    return { kind: 'json', text: prettyArgs(argsText) };
  }
  if (!isRecord(parsed)) {
    return { kind: 'json', text: prettyArgs(argsText) };
  }

  if (toolName === 'sandbox_exec' && typeof parsed.command === 'string') {
    const command = parsed.command;
    const truncated = command.length > APPROVAL_COMMAND_MAX_CHARS;
    return {
      kind: 'command',
      command: truncated ? command.slice(0, APPROVAL_COMMAND_MAX_CHARS) : command,
      truncated,
      omittedChars: truncated ? command.length - APPROVAL_COMMAND_MAX_CHARS : 0,
      extraText: extraArgsText(parsed, ['command']),
    };
  }

  if (
    toolName === 'sandbox_write_file' &&
    typeof parsed.path === 'string' &&
    typeof parsed.content === 'string'
  ) {
    const content = parsed.content;
    const newlineIndex = content.indexOf('\n');
    const rawFirstLine = newlineIndex === -1 ? content : content.slice(0, newlineIndex);
    const firstLineTruncated = rawFirstLine.length > APPROVAL_FIRST_LINE_MAX_CHARS;
    return {
      kind: 'write_file',
      path: parsed.path,
      firstLine: firstLineTruncated
        ? `${rawFirstLine.slice(0, APPROVAL_FIRST_LINE_MAX_CHARS)}…`
        : rawFirstLine,
      contentChars: content.length,
      hasMore: newlineIndex !== -1 || firstLineTruncated,
      extraText: extraArgsText(parsed, ['path', 'content']),
    };
  }

  return { kind: 'json', text: prettyArgs(argsText) };
}
