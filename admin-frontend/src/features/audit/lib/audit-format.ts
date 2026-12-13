/**
 * 审计页的展示纯逻辑（纯函数，无 React 依赖，node 环境 vitest 直接测）。
 *
 * 标签映射与后端语义逐项对齐，不要按字段名猜：
 * - `approval_source`（`app/db/models/tool_audit.py` 的 `APPROVAL_SOURCES`）：
 *   `preauthorized` = 闸门放行直接执行（预授权直行）；
 *   `approved` = 续跑时用户批准后执行；
 *   `denied` = 续跑时用户拒绝，未执行；
 *   `deferred` = 本轮需审批先暂缓，未执行（之后批准执行会再落一行 approved+结果）。
 * - `result_status`（`RESULT_STATUSES`）：`success`/`error` 是真执行后的成败，
 *   `denied`/`deferred` 与未执行绑定（故 `duration_ms` 为 null）。
 * - `risk_level`（`app/runtime/tool_registry.py` 的 `RiskLevel`）：
 *   read_only / interactive / safe_write / dangerous。
 *
 * 未知取值一律原样返回：后端是裸字符串加 CHECK，前端把未知值吞成空白只会掩盖问题。
 */

/** 审批来源下拉的全部选项（空串 = 不筛选）；标签取自下方的来源映射。 */
export const APPROVAL_SOURCE_FILTER_VALUES = [
  'preauthorized',
  'approved',
  'denied',
  'deferred',
] as const

const APPROVAL_SOURCE_LABELS: Record<string, string> = {
  preauthorized: '预授权直行',
  approved: '续跑批准',
  denied: '续跑拒绝',
  deferred: '本轮暂缓',
}

/** 审批来源的中文标签；未知取值原样显示，不至于在界面上留空白。 */
export function approvalSourceLabel(approvalSource: string): string {
  return APPROVAL_SOURCE_LABELS[approvalSource] ?? approvalSource
}

const RESULT_STATUS_LABELS: Record<string, string> = {
  success: '成功',
  error: '失败',
  denied: '已拒绝（未执行）',
  deferred: '已暂缓（未执行）',
}

/** 结果状态的中文标签；未知取值原样显示。 */
export function resultStatusLabel(resultStatus: string): string {
  return RESULT_STATUS_LABELS[resultStatus] ?? resultStatus
}

const RISK_LEVEL_LABELS: Record<string, string> = {
  read_only: '只读',
  interactive: '交互确认',
  safe_write: '安全写入',
  dangerous: '危险',
}

/** 风险等级的中文标签；未知取值原样显示。 */
export function riskLevelLabel(riskLevel: string): string {
  return RISK_LEVEL_LABELS[riskLevel] ?? riskLevel
}

/**
 * 管理审计的操作者展示：`actor_email` 是落库快照；为 null 表示这行没有操作者身份
 * （环境变量引导/脚本等无登录态写入），界面显示「系统/脚本」而不是空白。
 */
export function actorDisplayLabel(
  actorEmail: string | null | undefined
): string {
  const trimmed = actorEmail?.trim()
  return trimmed ? trimmed : '系统/脚本'
}

/**
 * 参数摘要只露哈希前 8 位：`args_hash` 是规范化入参的 sha256，截断后仍够审计页肉眼
 * 比对「是不是同一份参数」，而整串没有展示的必要。更重要的是前端绝不能脑补参数值——
 * 后端不存值，这里也就只有哈希与键名两样东西可显示。
 */
export function argsHashPrefix(argsHash: string | null | undefined): string {
  const trimmed = argsHash?.trim()
  if (!trimmed) return '—'
  return trimmed.length <= 8 ? trimmed : `${trimmed.slice(0, 8)}…`
}

/**
 * 长标识截短展示（用户 id、会话 id、目标 id）：超过 `maxLength` 只露前段，
 * 完整值由调用方放进 `title` 供悬停查看/复制。
 */
export function shortenId(
  value: string | null | undefined,
  maxLength = 8
): string {
  const trimmed = value?.trim()
  if (!trimmed) return '—'
  return trimmed.length <= maxLength
    ? trimmed
    : `${trimmed.slice(0, maxLength)}…`
}

/** 审计时间展示：服务端 ISO 时间转成查看者本地时区的 `YYYY-MM-DD HH:mm:ss`；非法值给占位符。 */
export function formatAuditTime(iso: string | null | undefined): string {
  if (!iso) return '—'
  const date = new Date(iso)
  if (Number.isNaN(date.getTime())) return '—'
  const pad = (part: number) => String(part).padStart(2, '0')
  return (
    `${date.getFullYear()}-${pad(date.getMonth() + 1)}-${pad(date.getDate())} ` +
    `${pad(date.getHours())}:${pad(date.getMinutes())}:${pad(date.getSeconds())}`
  )
}

/**
 * 工具耗时展示：后端单位是毫秒整数，denied/deferred 未执行故为 null，显示 `—`。
 * 始终用 ms 不换算成秒：审计比对的是同口径数字，换算单位反而要多做一步心算。
 */
export function formatDurationMs(
  durationMs: number | null | undefined
): string {
  if (durationMs === null || durationMs === undefined) return '—'
  return `${durationMs} ms`
}

/**
 * `datetime-local` 输入值 → 后端接受的 ISO 时间串：空或不完整（原生框敲一半）给
 * `undefined` 表示不发送，而不是把半截时间猜成一个时刻发过去。
 * 输入没有时区，按查看者本地时间解释（与 `formatAuditTime` 同口径地在浏览器本地成串）。
 */
export function datetimeLocalToIso(
  value: string | null | undefined
): string | undefined {
  const trimmed = value?.trim()
  if (!trimmed) return undefined
  const date = new Date(trimmed)
  if (Number.isNaN(date.getTime())) return undefined
  return date.toISOString()
}
