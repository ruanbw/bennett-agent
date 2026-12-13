/**
 * 非 2xx 的对话请求错误。
 *
 * 单独成模块（而不是放在 `chat-transport` 里）：错误分类模块要用它判断
 * 「值不值得给重试按钮」，而 `chat-transport` 在单测里常被整体 mock 掉；把类放在
 * 这里，mock 传输层时分类逻辑仍然拿得到真实的构造器。
 */

/**
 * 月度预算拒绝（429）的文案锚点——前后端之间唯一的脆弱耦合点，只此一处。
 *
 * 对应后端 `app/api/chat.py::enforce_monthly_token_budget` 的拒绝 detail：
 * `f"本月 token 用量已达上限（预算 {budget}），请联系管理员调整额度或下月再试。"`
 * 后端改这句文案时必须同步这里；普通限流的 detail（`app/api/rate_limit.py::too_many`
 * 的「请求过于频繁…」）不含它，不会被误判成预算拒绝。
 */
export const MONTHLY_BUDGET_DETAIL_ANCHOR = '本月 token 用量已达上限';

/** detail 是否为后端的月度预算拒绝文案（见锚点注释）。 */
export function isMonthlyBudgetDetail(detail: string | null | undefined): detail is string {
  return typeof detail === 'string' && detail.includes(MONTHLY_BUDGET_DETAIL_ANCHOR);
}

export class ChatRequestError extends Error {
  readonly status: number;
  /** 后端给的可外泄细节；响应体不是 JSON 时为 null。 */
  readonly detail: string | null;
  /** 429 时 `Retry-After` 的秒数；没有/解析不出为 null。 */
  readonly retryAfterSeconds: number | null;

  constructor(status: number, detail: string | null = null, retryAfterSeconds: number | null = null) {
    super(detail ? `HTTP ${status}: ${detail}` : `HTTP 错误: ${status}`);
    this.name = 'ChatRequestError';
    this.status = status;
    this.detail = detail;
    this.retryAfterSeconds = retryAfterSeconds;
  }
}
