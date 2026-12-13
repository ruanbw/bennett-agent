/**
 * 本月用量（`GET /api/usage/me`）：当前登录用户某个自然月的 token 账本合计。
 *
 * ## 口径——与会话级读数不是一回事
 *
 * 输入框下方的 `ComposerStats` / `ContextUsageIndicator` 是**本会话**口径：当前这轮
 * 上下文多长、这一整段对话累计多少。本文件是**本月**口径：账本里这个月每一轮的
 * `prompt_tokens` 与 `completion_tokens` 之和，两者不能混着看、也不能互相推算。
 *
 * 合计口径（`billedTokenTotal`）：主数字 = `prompt_tokens + completion_tokens`
 * （计费口径）。`cache_read_tokens` 是 prompt 的**子集**（命中提示缓存的那部分输入），
 * 已包含在 `prompt_tokens` 里，只能单列展示，绝不能再加进主数字——加了就是同一段
 * 输入算两次钱。`by_model` 每行同理：行内主数字仍是两项和，缓存单列。
 *
 * 字段与后端 `app/schemas/usage.py` 的 `MyUsageResponse` 同名（snake_case 线上契约）：
 * 顶层 `month` + 四个合计字段 + `by_model[]`（行里多一个路由键 `model`，即真正回答
 * 那些轮次的模型路由键，不是上游真实模型 id）。没有金额：账本只记 token。
 *
 * ## 失败降级：整节不渲染
 *
 * 这是设置页里一块纯展示的次要信息，取数失败（超时、500、响应形状不对）一律返回
 * `null` 由调用方整节隐藏，不弹错误条、不挡住改密码这些正事。与沙箱面板「这一块没
 * 数据就少一块」的降级方式一致。窗口月份由后端默认（当前月，UTC），前端不传
 * `month` 参数。
 */

import { apiFetch } from './api';

/**
 * 本月用量查询的超时（毫秒）。
 *
 * 与沙箱状态查询（`SANDBOX_REQUEST_TIMEOUT_MS`）同一个量级：这块信息挂在设置页
 * 打开时的一次拉取上，挂住就是那一节永远不出现、也不能无限等。10s 远大于正常响应
 * （本地后端几十毫秒），失败后整节隐藏而已，不值得更久。
 */
export const MONTHLY_USAGE_TIMEOUT_MS = 10_000;

/** 一个窗口内的 token 合计。字段是线上契约，与后端 `TokenTotals` 同名。 */
export interface TokenTotals {
  /** 计费口径的 prompt token 之和（每轮 billed 之和）。 */
  prompt_tokens: number;
  /** 输出 token 之和。 */
  completion_tokens: number;
  /** 命中提示缓存的 token 之和（prompt 的子集，只单列、不进主合计）。 */
  cache_read_tokens: number;
  /** 窗口内的轮次数（账本行数：一行 = 一轮，不是请求数）。 */
  turns: number;
}

/** 按模型的拆分；`model` 是路由键（answered_by），不是上游真实模型 id。 */
export interface ModelMonthlyUsage extends TokenTotals {
  model: string;
}

/** `GET /api/usage/me` 的响应：合计平铺在顶层，另带按模型拆分。 */
export interface MonthlyUsage extends TokenTotals {
  /** 统计窗口，格式 `YYYY-MM`（UTC）。 */
  month: string;
  by_model: ModelMonthlyUsage[];
}

/**
 * 计费口径合计：prompt + completion。
 *
 * `cache_read_tokens` 是 prompt 的子集，刻意不在这里：把它加进来会把同一段输入
 * 计两次。调用方需要展示缓存时读原字段单列。
 */
export function billedTokenTotal(
  totals: Pick<TokenTotals, 'prompt_tokens' | 'completion_tokens'>,
): number {
  return totals.prompt_tokens + totals.completion_tokens;
}

const MONTH_PATTERN = /^\d{4}-(0[1-9]|1[0-2])$/;

function asRecord(value: unknown): Record<string, unknown> | null {
  return value && typeof value === 'object' && !Array.isArray(value)
    ? (value as Record<string, unknown>)
    : null;
}

/**
 * 非负整数守卫：账本字段是整数计数，负数或非有限数一律视为坏数据。
 *
 * 返回 `null` 而不是夹到 0：顶层字段坏了说明这份响应根本不是账本形状，应当整节
 * 隐藏；夹成 0 会显示一个假的「本月用了 0 token」。
 */
function nonNegativeInt(value: unknown): number | null {
  return typeof value === 'number' && Number.isFinite(value) && value >= 0
    ? Math.floor(value)
    : null;
}

/** 读四项合计字段；任一项缺失/非法就认不出这份响应是账本，整份返回 null。 */
function parseTokenTotals(record: Record<string, unknown>): TokenTotals | null {
  const prompt = nonNegativeInt(record.prompt_tokens);
  const completion = nonNegativeInt(record.completion_tokens);
  const cacheRead = nonNegativeInt(record.cache_read_tokens);
  const turns = nonNegativeInt(record.turns);
  if (prompt === null || completion === null || cacheRead === null || turns === null) {
    return null;
  }
  return {
    prompt_tokens: prompt,
    completion_tokens: completion,
    cache_read_tokens: cacheRead,
    turns,
  };
}

/**
 * 解析 `by_model`：逐条守卫，坏条目（没有路由键、合计字段非法）丢掉，不连累其余行
 * 与顶层合计——顶层账本是权威数，一行拆分坏了不该让整节消失。
 *
 * 排序按计费合计降序（用量最大的模型在最前面），并列时按路由键字典序，保证同
 * 一份数据每次渲染顺序稳定。后端也可以不保证顺序，前端排一次不依赖它。
 */
function parseByModel(value: unknown): ModelMonthlyUsage[] {
  if (!Array.isArray(value)) return [];
  const rows: ModelMonthlyUsage[] = [];
  for (const entry of value) {
    const record = asRecord(entry);
    if (!record) continue;
    const model = typeof record.model === 'string' && record.model ? record.model : null;
    if (!model) continue;
    const totals = parseTokenTotals(record);
    if (!totals) continue;
    rows.push({ model, ...totals });
  }
  rows.sort((a, b) => {
    const byTotal = billedTokenTotal(b) - billedTokenTotal(a);
    return byTotal !== 0 ? byTotal : a.model.localeCompare(b.model);
  });
  return rows;
}

/**
 * 把响应体收窄成 `MonthlyUsage`。
 *
 * 认不出（不是对象、`month` 形状不对、四项合计任一缺失/为负）就返回 null，由调用方
 * 整节隐藏；`by_model` 缺失或不是数组只退化成空列表，顶层合计照常展示。
 */
export function parseMonthlyUsage(payload: unknown): MonthlyUsage | null {
  const record = asRecord(payload);
  if (!record) return null;
  const month = typeof record.month === 'string' ? record.month : null;
  if (!month || !MONTH_PATTERN.test(month)) return null;
  const totals = parseTokenTotals(record);
  if (!totals) return null;
  return { month, ...totals, by_model: parseByModel(record.by_model) };
}

/**
 * 拉取本月用量。
 *
 * 走 `apiFetch`（同源 cookie、基址、401 全局处理），不传 `month`：窗口由后端按
 * 当前月（UTC）默认。一切失败——网络/超时、非 200、响应认不出来——都返回 `null`
 * 而不是抛出：这块是次要展示信息，失败时整节隐藏即可，不该冒到界面上变成错误条。
 * 例外是 401：`apiFetch` 已有的全局监听会退回登录页，那是会话过期的正确反应，
 * 本函数不吞它（吞了反而会让用户停在一个假登录态上看不到这一节）。
 */
export async function fetchMonthlyUsage(): Promise<MonthlyUsage | null> {
  try {
    const res = await apiFetch('/api/usage/me', {
      timeoutMs: MONTHLY_USAGE_TIMEOUT_MS,
    });
    if (!res.ok) return null;
    return parseMonthlyUsage(await res.json());
  } catch {
    return null;
  }
}
