/** 与服务端 `app/tools/todo.py` 的 TodoStatus 对齐。 */
export type TodoStatus = "pending" | "in_progress" | "completed";

export interface ParsedTodo {
  content: string;
  status: TodoStatus;
}

/**
 * 解析参数里的清单快照。
 *
 * 与服务端 `normalize_todos` 同口径：逐项校验，任何一项不合法整体放弃——半份清单
 * 会让人误以为另一部分任务被丢掉了。返回 null 表示不可展示。
 */
export function parseTodoArgs(
  argsText: string | null | undefined,
): { todos: ParsedTodo[]; empty: boolean } | null {
  if (!argsText) return null;
  let parsed: unknown;
  try {
    parsed = JSON.parse(argsText);
  } catch {
    return null;
  }
  if (!parsed || typeof parsed !== "object" || Array.isArray(parsed)) return null;
  const raw = (parsed as { todos?: unknown }).todos;
  if (!Array.isArray(raw)) return null;

  const todos: ParsedTodo[] = [];
  for (const item of raw) {
    if (!item || typeof item !== "object" || Array.isArray(item)) return null;
    const content = (item as { content?: unknown }).content;
    const status = (item as { status?: unknown }).status;
    if (typeof content !== "string") return null;
    // 与服务端 `_normalize_content` 同口径：折叠所有空白串为单个空格（多行内容会破坏行渲染）。
    const normalized = content.split(/\s+/).filter(Boolean).join(" ");
    if (normalized === "") return null;
    if (status !== "pending" && status !== "in_progress" && status !== "completed") return null;
    todos.push({ content: normalized, status });
  }
  return { todos, empty: todos.length === 0 };
}

/**
 * 从会话消息里取**当前**清单：倒序找第一条参数可解析的 `todo_write` 调用。
 *
 * - 找到的调用是空清单 → 返回 `{ todos: [], empty: true }`（明确清空，面板隐藏）；
 * - 没有任何可解析的调用 → 返回 null（本会话没用过清单工具）。
 *
 * 兼容两种形状：运行时状态 `message.parts` 与外部存储转换前的 `message.content`。
 */
export function deriveLatestTodos(
  messages: readonly unknown[],
): { todos: ParsedTodo[]; empty: boolean } | null {
  for (let i = messages.length - 1; i >= 0; i -= 1) {
    const message = messages[i] as { parts?: unknown[]; content?: unknown[] } | undefined;
    const parts = Array.isArray(message?.parts) ? message.parts : Array.isArray(message?.content) ? message.content : [];
    for (let j = parts.length - 1; j >= 0; j -= 1) {
      const part = parts[j] as { type?: unknown; toolName?: unknown; argsText?: unknown } | undefined;
      if (part?.type !== "tool-call" || part.toolName !== "todo_write") continue;
      const parsed = parseTodoArgs(typeof part.argsText === "string" ? part.argsText : null);
      if (parsed) return parsed;
    }
  }
  return null;
}

/** 折叠行的进度摘要：`X/Y 已完成`，进行中再点名第一条活跃任务（与 DSH 的 planSummary 一致）。 */
export function todoSummary(todos: readonly ParsedTodo[]): string {
  const done = todos.filter((t) => t.status === "completed").length;
  const active = todos.filter((t) => t.status === "in_progress");
  const head = `${done}/${todos.length} 已完成`;
  const first = active[0]?.content;
  return first ? `${head} · ${first}` : head;
}
