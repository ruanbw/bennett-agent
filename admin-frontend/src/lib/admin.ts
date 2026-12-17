/**
 * 管理后台接口客户端。
 *
 * 与 `lib/auth.ts` 同样的分工：这里只做「请求 + 归一化 + 错误翻译」，不持有 React
 * 状态。组件层负责加载/刷新/表单草稿；纯函数（`buildProviderPayload`、
 * `describeAdminError`）放在这里是为了能在 node 环境的 vitest 里直接测。
 *
 * 后端对应实现：`app/api/admin.py`。所有接口都要求超级管理员，普通用户会拿到 403。
 */
import { apiFetch, readErrorDetail } from './api'

// ---------------------------------------------------------------------
// 线上契约（snake_case 与后端一致）
// ---------------------------------------------------------------------
export interface AdminProvider {
  id: string
  name: string
  slug: string
  base_url: string
  api_key_hint: string | null
  enabled: boolean
  model_count: number
  /** 已启用模型数。可选：后端滚动升级期间老实例不返回，按 0 处理。 */
  enabled_model_count?: number
  created_at: string
  /** 认证方式：API Key 放进哪个请求头（bearer / x-api-key / x-goog-api-key / none）。 */
  auth_style: string
  /** 创建时使用的内置预设 key；自定义添加为 null。 */
  preset_key: string | null
  /** 固定请求头（如 Anthropic 的 anthropic-version）。可选：老后端不返回时按空对象处理。 */
  extra_headers?: Record<string, string>
}

export interface AdminModel {
  id: string
  provider_id: string
  /** 对外路由键：`{provider.slug}/{model_id}`，对话请求用它。 */
  key: string
  model_id: string
  display_name: string
  description: string | null
  reasoning: boolean | null
  supported_reasoning_levels: string[]
  context_window: number | null
  max_output_tokens: number | null
  enabled: boolean
  is_default: boolean
  /** 谁能用这个模型：角色等级下限（`user`=全员）。可选：老后端不返回时按 `user` 处理。 */
  min_role?: string
  /** 是否支持图片：`null`=未知（不拦截带图请求），`false`=明确不支持。可选：老后端按未知处理。 */
  supports_vision?: boolean | null
  /** 最近一次同步的上游原始条目；手动添加或从未同步过为 null。 */
  raw: Record<string, unknown> | null
}

/** 内置厂商预设（`GET /api/admin/provider-presets`）。 */
export interface ProviderPreset {
  key: string
  name: string
  base_url: string
  auth_style: string
  api_key_url: string
  needs_api_key: boolean
  note: string
  /** 选择界面的分组：overseas=海外厂商 / cn=国内厂商 / local=本机网关。 */
  group: string
}

export interface AdminUser {
  id: string
  email: string
  is_active: boolean
  is_superuser: boolean
  is_verified: boolean
  /** 角色：`user` / `admin` / `superadmin`。展示徒标与按钮可用性靠它。 */
  role: string
}

/**
 * 可以通过管理端接口设置的角色。
 *
 * `superadmin` 刻意不在里面：最高一档只能经运维通道（`scripts/seed_admin.py`）授予，
 * 不能通过 HTTP 互相提权。后端 `RoleUpdate` 里的 `Literal` 与这个类型必须一致。
 */
export type SettableRole = 'user' | 'admin'

export const ROLE_LABELS: Record<string, string> = {
  user: '普通用户',
  admin: '管理员',
  superadmin: '超级管理员',
}

export interface AdminUserPage {
  items: AdminUser[]
  total: number
  limit: number
  offset: number
}

/**
 * 管理动作审计一行（`GET /api/admin/audit`，后端 `AdminAuditRead`）。
 *
 * 字段与后端逐字对齐（snake_case，不在前端改名）：`actor_email` 是落库时快照，
 * 操作者被删后仍在；无操作者身份的写入（环境变量引导/脚本）两者为 `null`。
 * `changed_fields` 只含字段名数组，绝不含值。
 */
export interface AdminAuditRead {
  id: number
  actor_user_id: string | null
  actor_email: string | null
  action: string
  target_type: string
  target_id: string | null
  changed_fields: string[]
  ip: string | null
  created_at: string
}

/** `GET /api/admin/audit` 的分页响应：`total` 是筛选后总数。 */
export interface AdminAuditPage {
  items: AdminAuditRead[]
  total: number
  limit: number
  offset: number
}

/**
 * 管理动作审计的筛选参数，与后端 query 参数同名：`start` 含、`end` 不含（半开区间）。
 * 本批页面只暴露 action/target_type/start/end 的控件；`actor_user_id` 在数据层保留，
 * 供将来按操作者筛选用（UUID 文本框输错会直接 422，先不放进界面）。
 */
export interface AdminAuditParams {
  action?: string
  target_type?: string
  actor_user_id?: string
  start?: string
  end?: string
  limit?: number
  offset?: number
}

/**
 * 工具审计的审批来源（`approval_source` 过滤取值，后端 pattern 校验、拼错 422）。
 * 语义见 `app/db/models/tool_audit.py`：预授权直行 / 续跑批准 / 续跑拒绝 / 本轮暂缓。
 */
export type ToolApprovalSource =
  'preauthorized' | 'approved' | 'denied' | 'deferred'

/**
 * 工具审计一行（`GET /api/admin/tool-audit`，后端 `ToolAuditRead`）。
 *
 * 隐私契约：只有 `args_hash`（规范化入参 sha256 hex，前端只显示前 8 位）与
 * `arg_keys`（顶层参数键名），后端根本不存参数值，前端绝不能期待有值字段。
 * `approval_source`/`result_status` 后端是裸 `str`（另有 CHECK 约束取值），这里
 * 同样按 `string` 收，展示层对已知取值给中文标签、未知取值原样显示。
 */
export interface ToolAuditRead {
  id: number
  user_id: string
  conversation_id: string | null
  tool_name: string
  risk_level: string | null
  approval_source: string
  args_hash: string
  arg_keys: string[]
  result_status: string
  duration_ms: number | null
  created_at: string
}

/** `GET /api/admin/tool-audit` 的分页响应：`total` 是筛选后总数。 */
export interface ToolAuditPage {
  items: ToolAuditRead[]
  total: number
  limit: number
  offset: number
}

/** 工具审计筛选参数，与后端 query 同名：`created_from` 含、`created_to` 不含。 */
export interface ToolAuditParams {
  user_id?: string
  tool_name?: string
  approval_source?: ToolApprovalSource
  created_from?: string
  created_to?: string
  limit?: number
  offset?: number
}

/**
 * 一个窗口内的 token 合计。字段名与后端 `app/schemas/usage.py` 的 `TokenTotals`
 * 同名（snake_case 线上契约），不在前端改名。
 *
 * 口径：计费主数字只算 `prompt_tokens + completion_tokens`；`cache_read_tokens`
 * 是 prompt 的子集（命中提示缓存的那部分输入），已含在 prompt 里，只能单列展示，
 * 不能再加进主数字——加了就是同一段输入算两次钱。`turns` 是轮次（账本行数），
 * 不是请求数：一轮里有工具调用会发多次请求，但只落一行。
 */
export interface AdminTokenTotals {
  prompt_tokens: number
  completion_tokens: number
  /** prompt 的子集，只单列、不进主合计。 */
  cache_read_tokens: number
  turns: number
}

/** 按模型的拆分；`model` 是路由键（answered_by），不是上游真实模型 id。 */
interface AdminModelUsageBreakdown extends AdminTokenTotals {
  model: string
}

/** 按用户的拆分（汇总用，本批只展示全站合计，不做用户排行）。 */
interface AdminUserUsageBreakdown extends AdminTokenTotals {
  user_id: string
}

/** `GET /api/admin/usage/summary`：某月全站用量，合计 + 按模型 / 按用户拆分。 */
export interface AdminUsageSummary extends AdminTokenTotals {
  /** 统计窗口，格式 `YYYY-MM`（UTC）。 */
  month: string
  by_model: AdminModelUsageBreakdown[]
  by_user: AdminUserUsageBreakdown[]
}

export interface ProviderSyncResult {
  fetched: number
  created: number
  updated: number
  /** 本次新增里已启用的个数。同步默认不启用新模型（见 `syncProvider` 的注释）。 */
  created_enabled?: number
}

export interface ProviderTestResult {
  ok: boolean
  model_count: number
  error: string | null
}

/**
 * 配置项的控件类型。
 *
 * `secret` 与 `str` 分成两种而不是靠 `is_secret` 一个标记：机密的 `value` 恒为 `null`、
 * 只回掩码（`value_hint`），编辑必须走「弹窗输入新值」的独立流程。当成普通字符串渲染时
 * 输入框是空的，管理员会以为密钥丢了，然后在「保存」里把密钥清空。
 */
type SystemConfigKind =
  'int' | 'float' | 'bool' | 'enum' | 'str' | 'secret' | 'csv'

/** `caution` 的项保存前必须二次确认；风险说明按项在前端给（见 `configRiskNote`）。 */
type SystemConfigRisk = 'normal' | 'caution'

/**
 * 单个配置项。字段与后端 snake_case 一致，不在这里改名——归一化成驼峰只会多一层
 * 需要与后端同步维护的映射，而这条链路上没有第二个消费者。
 */
export interface AdminSystemConfigItem {
  /** 环境变量名，同时是 PUT/DELETE 的路径参数（如 `CONTEXT_GUARD_MODE`）。 */
  key: string
  /** 后端 Settings 上的字段名（如 `context_guard_mode`），排查时用来对照代码。 */
  field: string
  label: string
  help: string
  kind: SystemConfigKind
  /** 只有 `enum` 有：可选取值。其余为 null。 */
  choices: string[] | null
  /**
   * 当前**生效**值。机密的恒为 null（只回 `value_hint`）；bool/int/float 是原生类型，
   * 其余是字符串。
   */
  value: string | number | boolean | null
  /** 是否在库里被改过（false = 只有 `.env` 或代码默认值）。 */
  is_overridden: boolean
  /** 默认值的展示文案；数字/枚举直接显示，机密显示掩码。 */
  default_text: string
  is_secret: boolean
  /** 机密项的掩码串（只露头尾几位）；未配置为 null。 */
  value_hint: string | null
  minimum: number | null
  maximum: number | null
  /** `minimum` / `maximum` 是否为开区间（后端字段约束是 `gt=` / `lt=`）。 */
  minimum_exclusive: boolean
  maximum_exclusive: boolean
  risk: SystemConfigRisk
  /** 仅 superadmin 可修改（后端 `requires_superadmin` 的投影）：界面据此提前禁用。 */
  superadmin_only: boolean
  /** 改动要重启进程才生效（例如只在启动时读一次的日志与开关）。 */
  restart_required: boolean
  /** 从未改过时为 null。 */
  updated_at: string | null
  updated_by: string | null
}

export interface AdminSystemConfigGroup {
  key: string
  label: string
  description: string
  items: AdminSystemConfigItem[]
}

/** `GET /api/admin/system-config`：整份目录。分组与项都是后端决定的固定集合。 */
export interface AdminSystemConfigCatalog {
  groups: AdminSystemConfigGroup[]
}

// ---------------------------------------------------------------------
// 请求
// ---------------------------------------------------------------------
export class AdminApiError extends Error {
  readonly status: number

  constructor(message: string, status: number) {
    super(message)
    this.name = 'AdminApiError'
    this.status = status
  }
}

/**
 * 管理端数据请求的超时（毫秒）。
 *
 * 此前 `request()` 从不传 `timeoutMs`：`apiFetch` 在没有超时的时候把生死交给浏览器，
 * 反代建连挂住、上游 TCP 半开、云 LB 黑洞时 fetch 永不 settle，管理面板就停在永久
 * loading——用户既拿不到错误、也没有重试入口，只能刷新页面（而刷新后又卡在同一处）。
 *
 * 20s 宽于正常最慢的管理接口（用户列表分页、同步上游模型的**启动**那一段），又明显
 * 短于耐心。比认证的 15s（`AUTH_TIMEOUT_MS`）宽松是有意的：登录是用户正盯着的动作，
 * 该更早给结论；数据请求允许慢一点，但同样不能无限等。
 */
export const ADMIN_REQUEST_TIMEOUT_MS = 20_000

/** 超时的用户文案：与「后端拒绝」区分开，用户才知道该重试而不是去改数据。 */
export const ADMIN_TIMEOUT_MESSAGE = `请求超时：服务器 ${ADMIN_REQUEST_TIMEOUT_MS / 1000} 秒内没有响应，请稍后重试`

/**
 * 是否是「超时/中断」。
 *
 * `AbortSignal.timeout` 抛的是 name 为 `TimeoutError` 的 DOMException；老 WebView 走
 * `api.ts` 里的降级实现，中止原因同样是 TimeoutError。顺带认 `AbortError`：部分浏览器
 * 把它当成同一种中止，漏判就会退回那句没有信息量的兜底文案。
 */
function isTimeoutError(error: unknown): boolean {
  const name = (error as { name?: unknown } | null)?.name
  return name === 'TimeoutError' || name === 'AbortError'
}

async function request<T>(path: string, init?: RequestInit): Promise<T> {
  let response: Response
  try {
    response = await apiFetch(path, {
      ...init,
      // 每个管理端数据请求都必须带超时：漏传一次，那个面板就会在反代挂住时永久 loading
      timeoutMs: ADMIN_REQUEST_TIMEOUT_MS,
      headers: {
        ...(init?.body ? { 'Content-Type': 'application/json' } : {}),
        ...(init?.headers ?? {}),
      },
    })
  } catch (error) {
    // 超时不是 HTTP 响应，没有 status/detail 可翻译：直接上抛的话 `describeFailure`
    // 只能回「操作失败，请稍后重试」，用户分不清是网络卡了还是后端拒绝了。
    if (isTimeoutError(error))
      throw new AdminApiError(ADMIN_TIMEOUT_MESSAGE, 408)
    throw error
  }

  if (!response.ok) {
    // 403 的 detail 是框架给的 "Forbidden"，翻成用户能懂的话；其余沿用后端文案
    const detail = await readErrorDetail(response)
    throw new AdminApiError(
      describeAdminError({ status: response.status, detail }),
      response.status
    )
  }

  if (response.status === 204) return undefined as T
  return (await response.json()) as T
}

export interface ProviderPayload {
  name?: string
  base_url?: string
  api_key?: string
  enabled?: boolean
  extra_headers?: Record<string, string>
  /** 仅创建时有意义：从内置厂商预设一键创建，后端据此带入认证方式与固定头。 */
  preset_key?: string
}

/** 草稿里表示「不使用预设、手动填写地址」的哨兵值。 */
export const CUSTOM_PRESET_KEY = 'custom'

export interface ProviderDraft {
  name: string
  baseUrl: string
  /**
   * 选中的预设 key；`custom` 表示手动填写地址。空串只在新增表单里出现，
   * 是「厂商下拉还没选」的占位，语义与 `custom` 相同（校验与请求体都按无预设处理）。
   */
  presetKey: string
  /** 创建时为空 = 不配置密钥；编辑时为空 = 保持不变。 */
  apiKey: string
  enabled: boolean
  /** 编辑时显式清空已保存的密钥。 */
  clearApiKey: boolean
  /** 已保存的固定请求头：编辑时从 AdminProvider.extra_headers 回填并原样回传。 */
  extraHeaders?: Record<string, string>
}

/** 是否走厂商预设：`custom` 与「还没选」的空串都算自定义地址。 */
export function isPresetKey(presetKey: string): boolean {
  return presetKey !== CUSTOM_PRESET_KEY && presetKey !== ''
}

export function buildProviderPayload(
  draft: ProviderDraft,
  mode: 'create' | 'edit'
): ProviderPayload {
  const payload: ProviderPayload = {
    name: draft.name.trim(),
    enabled: draft.enabled,
  }
  // 编辑时把已保存的固定请求头原样回传：换 Base URL 的凭据表态守卫要求对既有
  // extra_headers 重供或显式清空，前端不回传就会被 400 拒掉（Anthropic 预设就带
  // anthropic-version）。创建时不发：空对象会覆盖后端预设带入的固定头。
  if (Object.keys(draft.extraHeaders ?? {}).length > 0)
    payload.extra_headers = draft.extraHeaders

  const apiKey = draft.apiKey.trim()
  if (mode === 'create') {
    const baseUrl = draft.baseUrl.trim()
    if (baseUrl) payload.base_url = baseUrl
    if (isPresetKey(draft.presetKey)) payload.preset_key = draft.presetKey
    if (apiKey) payload.api_key = apiKey
    return payload
  }

  // 编辑时留空 = 不修改：后端 `ProviderUpdate.base_url` 是 `min_length=1`，发空串直接 422；
  // 不带这个键则保持已保存的地址（与下面 api_key 的「留空 = 不修改」同一套语义）。
  const baseUrl = draft.baseUrl.trim()
  if (baseUrl) payload.base_url = baseUrl
  if (draft.clearApiKey) {
    payload.api_key = ''
  } else if (apiKey) {
    payload.api_key = apiKey
  }
  return payload
}

export function listProviders(): Promise<AdminProvider[]> {
  return request<AdminProvider[]>('/api/admin/providers')
}

export function listProviderPresets(): Promise<ProviderPreset[]> {
  return request<ProviderPreset[]>('/api/admin/provider-presets')
}

export function createProvider(
  payload: ProviderPayload
): Promise<AdminProvider> {
  return request<AdminProvider>('/api/admin/providers', {
    method: 'POST',
    body: JSON.stringify(payload),
  })
}

export function updateProvider(
  id: string,
  payload: ProviderPayload
): Promise<AdminProvider> {
  return request<AdminProvider>(`/api/admin/providers/${id}`, {
    method: 'PATCH',
    body: JSON.stringify(payload),
  })
}

export function deleteProvider(id: string): Promise<void> {
  return request<void>(`/api/admin/providers/${id}`, { method: 'DELETE' })
}

export function testProvider(id: string): Promise<ProviderTestResult> {
  return request<ProviderTestResult>(`/api/admin/providers/${id}/test`, {
    method: 'POST',
  })
}

/**
 * 同步上游模型清单。
 *
 * 新模型默认**不启用**：启用即意味着每个登录用户都能用服务端 key 调它，而目录化提供商一次同步
 * 就是几百个模型、含按 token 计价的高价项。「开放整个目录」必须是一次独立决定，所以这里不传
 * `enable_new`——要开放就走 `setProviderModelsEnabled`（模型列表里的「全部启用」）。
 */
export function syncProvider(id: string): Promise<ProviderSyncResult> {
  return request<ProviderSyncResult>(`/api/admin/providers/${id}/sync`, {
    method: 'POST',
  })
}

/** 一次性启用/停用某提供商下的全部模型；返回实际改动的行数。 */
export function setProviderModelsEnabled(
  providerId: string,
  enabled: boolean
): Promise<{ updated: number }> {
  return request<{ updated: number }>(
    `/api/admin/providers/${providerId}/models`,
    {
      method: 'PATCH',
      body: JSON.stringify({ enabled }),
      headers: { 'Content-Type': 'application/json' },
    }
  )
}

export function listProviderModels(providerId: string): Promise<AdminModel[]> {
  return request<AdminModel[]>(`/api/admin/providers/${providerId}/models`)
}

export interface ModelPayload {
  model_id?: string
  display_name?: string
  reasoning?: boolean | null
  supported_reasoning_levels?: string[]
  context_window?: number | null
  max_output_tokens?: number | null
  enabled?: boolean
  is_default?: boolean
  min_role?: string
  supports_vision?: boolean | null
}

/** 模型可用角色的三档；与后端 `app.roles.ALL_ROLES` 一致（`min_role` 的合法取值）。 */
export type ModelRole = 'user' | 'admin' | 'superadmin'

export interface ModelDraft {
  displayName: string
  /** 空串 = 清空（null）；否则必须是正整数。 */
  contextWindow: string
  maxOutputTokens: string
  /** 推理能力：`null` = 未知（上游未声明，仍展示思考等级选择器），`false` = 明确不支持。 */
  reasoning: boolean | null
  /** 谁能用这个模型：角色等级下限；`user` = 全员可用（存量默认）。 */
  minRole: ModelRole
  /** 图片能力：`null` = 未知（不拦截带图请求），`false` = 明确不支持。 */
  supportsVision: boolean | null
}

function parseOptionalTokenLimit(value: string): number | null {
  const trimmed = value.trim()
  if (!trimmed) return null
  if (!/^\d+$/.test(trimmed)) return null
  const parsed = Number(trimmed)
  return Number.isSafeInteger(parsed) && parsed > 0 ? parsed : null
}

export function buildModelPayload(draft: ModelDraft): ModelPayload {
  return {
    display_name: draft.displayName.trim(),
    context_window: parseOptionalTokenLimit(draft.contextWindow),
    max_output_tokens: parseOptionalTokenLimit(draft.maxOutputTokens),
    reasoning: draft.reasoning,
    min_role: draft.minRole,
    supports_vision: draft.supportsVision,
  }
}

export function createProviderModel(
  providerId: string,
  payload: ModelPayload
): Promise<AdminModel> {
  return request<AdminModel>(`/api/admin/providers/${providerId}/models`, {
    method: 'POST',
    body: JSON.stringify(payload),
  })
}

export function updateModel(
  modelId: string,
  payload: ModelPayload
): Promise<AdminModel> {
  return request<AdminModel>(`/api/admin/models/${modelId}`, {
    method: 'PATCH',
    body: JSON.stringify(payload),
  })
}

export function deleteModel(modelId: string): Promise<void> {
  return request<void>(`/api/admin/models/${modelId}`, { method: 'DELETE' })
}

/** 用户列表的状态筛选：`all` 不传参数（后端默认也是 all）。 */
export type UserStatusFilter = 'all' | 'active' | 'banned'

export function listUsers(params: {
  query?: string
  status?: UserStatusFilter
  limit?: number
  offset?: number
}): Promise<AdminUserPage> {
  const search = new URLSearchParams()
  if (params.query?.trim()) search.set('query', params.query.trim())
  if (params.status && params.status !== 'all')
    search.set('status', params.status)
  if (params.limit !== undefined) search.set('limit', String(params.limit))
  if (params.offset !== undefined) search.set('offset', String(params.offset))

  const suffix = search.toString() ? `?${search.toString()}` : ''
  return request<AdminUserPage>(`/api/admin/users${suffix}`)
}

/**
 * 管理动作审计的查询串构造（纯函数，便于单测）：文本参数 trim 后为空不发送，
 * `limit`/`offset` 仅在显式给出时发送（不传由后端默认 50/0）。
 * 返回带 `?` 前缀的串；没有参数时返回空串。
 */
export function buildAdminAuditQuery(params: AdminAuditParams): string {
  const search = new URLSearchParams()
  if (params.action?.trim()) search.set('action', params.action.trim())
  if (params.target_type?.trim())
    search.set('target_type', params.target_type.trim())
  if (params.actor_user_id?.trim())
    search.set('actor_user_id', params.actor_user_id.trim())
  if (params.start?.trim()) search.set('start', params.start.trim())
  if (params.end?.trim()) search.set('end', params.end.trim())
  if (params.limit !== undefined) search.set('limit', String(params.limit))
  if (params.offset !== undefined) search.set('offset', String(params.offset))

  const query = search.toString()
  return query ? `?${query}` : ''
}

/** 分页查询管理动作审计（最新在前；筛选后总数在响应的 `total` 里）。只读，无写接口。 */
export function listAdminAudit(
  params: AdminAuditParams = {}
): Promise<AdminAuditPage> {
  return request<AdminAuditPage>(
    `/api/admin/audit${buildAdminAuditQuery(params)}`
  )
}

/** 工具审计的查询串构造（纯函数）：与 `buildAdminAuditQuery` 同口径，空文本不发送。 */
export function buildToolAuditQuery(params: ToolAuditParams): string {
  const search = new URLSearchParams()
  if (params.user_id?.trim()) search.set('user_id', params.user_id.trim())
  if (params.tool_name?.trim()) search.set('tool_name', params.tool_name.trim())
  if (params.approval_source)
    search.set('approval_source', params.approval_source)
  if (params.created_from?.trim())
    search.set('created_from', params.created_from.trim())
  if (params.created_to?.trim())
    search.set('created_to', params.created_to.trim())
  if (params.limit !== undefined) search.set('limit', String(params.limit))
  if (params.offset !== undefined) search.set('offset', String(params.offset))

  const query = search.toString()
  return query ? `?${query}` : ''
}

/** 分页查询工具执行与审批审计（最新在前）。只读；响应里仍只有参数哈希与键名，没有参数值。 */
export function listToolAudit(
  params: ToolAuditParams = {}
): Promise<ToolAuditPage> {
  return request<ToolAuditPage>(
    `/api/admin/tool-audit${buildToolAuditQuery(params)}`
  )
}

/**
 * 取全站本月用量汇总（`GET /api/admin/usage/summary`）。
 *
 * 不传 `month`：窗口由后端按当前月（UTC）默认，与用户端 `/api/usage/me` 同一窗口
 * 口径（只是范围从「自己」换成「全站」）。失败照常上抛，由概览页把这张卡降级成
 * 占位，不连累整页其他统计（见 overview 的取数注释）。
 */
export function getAdminUsageSummary(): Promise<AdminUsageSummary> {
  return request<AdminUsageSummary>('/api/admin/usage/summary')
}

/**
 * 把页码偏移夹进「按当前总数仍存在的最后一页」。
 *
 * 典型场景：第 2 页只剩 1 个用户，管理员把他封禁后总数从 21 变成 20——原 offset=20
 * 已经越界，不夹回去就会停在一个永远空着的第 2 页，看起来像「用户被删光了」。
 * 纯函数便于在 node 环境测试；limit <= 0 属于调用方 bug，按第 0 页处理。
 */
export function clampUsersOffset(
  offset: number,
  limit: number,
  total: number
): number {
  if (limit <= 0 || total <= 0) return 0
  const lastOffset = (Math.ceil(total / limit) - 1) * limit
  return Math.max(0, Math.min(offset, lastOffset))
}

export function banUser(userId: string): Promise<AdminUser> {
  return request<AdminUser>(`/api/admin/users/${userId}/ban`, {
    method: 'POST',
  })
}

export function unbanUser(userId: string): Promise<AdminUser> {
  return request<AdminUser>(`/api/admin/users/${userId}/unban`, {
    method: 'POST',
  })
}

/**
 * 设置用户角色（仅 superadmin）。
 *
 * 成功后后端会删掉该用户的全部会话，因此对方下一次请求就是 401，需要重新登录。
 */
export function setUserRole(
  userId: string,
  role: SettableRole
): Promise<AdminUser> {
  return request<AdminUser>(`/api/admin/users/${userId}/role`, {
    method: 'PATCH',
    body: JSON.stringify({ role }),
  })
}

export interface CreateUserPayload {
  email: string
  password: string
  /** 只能选 `user` / `admin`：超管不可经 HTTP 授予，与后端 `AdminUserCreate` 的 Literal 对齐。 */
  role: SettableRole
}

/**
 * 管理员建号（仅 superadmin，与改角色同级）。
 *
 * 邮箱已被注册时后端回 409「该邮箱已被注册」，由 `describeFailure` 原样显示；
 * 密码不合规回 400 带具体原因（至少 12 位）。成功返回新建的 `AdminUser`。
 */
export function createUser(payload: CreateUserPayload): Promise<AdminUser> {
  return request<AdminUser>('/api/admin/users', {
    method: 'POST',
    body: JSON.stringify(payload),
  })
}

/**
 * 删除用户：级联清除该用户全部数据（会话/同步/对话与消息/附件/用量账本/工具审计/环境租约），不可恢复。
 *
 * 后端守卫与封禁同级对称，界面先按同一规则禁用按钮；最后一个超管在后端还有原子守卫拒绝。
 */
export function deleteUser(userId: string): Promise<void> {
  return request<void>(`/api/admin/users/${userId}`, { method: 'DELETE' })
}

/** 签发重置链接的响应：一次性令牌 + 有效期秒数（框架默认 3600）。令牌只显示这一次，页面不持久化。 */
export interface PasswordResetLink {
  reset_token: string
  expires_in: number
}

/**
 * 为用户签发密码重置令牌（与封禁同级）。已封禁账号后端拒绝（改密也登录不了）。
 * 目前用户端没有消费该令牌的页面：管理员把令牌通过安全渠道手动转交用户。
 */
export function issuePasswordResetLink(
  userId: string
): Promise<PasswordResetLink> {
  return request<PasswordResetLink>(`/api/admin/users/${userId}/reset-link`, {
    method: 'POST',
  })
}

/**
 * 取系统配置目录。
 *
 * 一次返回全部分组（而不是 `?group=` 分页取）：六组加起来的项数是几十，页面切换分组时
 * 有整份目录就能立刻渲染，也才能给「分组不存在」一个带可用分组清单的空状态。
 */
export function fetchSystemConfig(): Promise<AdminSystemConfigCatalog> {
  return request<AdminSystemConfigCatalog>('/api/admin/system-config')
}

/**
 * PUT 请求体里的 `value` 统一是字符串。
 *
 * 契约只给了 `{"value":"reject"}` 这一种形状，而 `kind` 有七种。发字符串对两种后端写法
 * 都成立：`value: str` 直接接受，`str | int | float | bool` 的宽松联合类型也会把
 * `"true"` / `"30"` 强制成对应类型。反过来发原生布尔或数字，一旦后端是 `value: str`
 * 就是 422，而那个 422 的 detail 是一串字段路径校验错误，看不出问题出在控件上。
 */
function systemConfigWireValue(
  value: string | number | boolean | null
): string {
  if (value === null) return ''
  return String(value)
}

/** 改一项配置，返回改完后的 item（用于原地替换目录缓存，不再整页重取）。 */
export function updateSystemConfig(
  key: string,
  value: string | number | boolean | null
): Promise<AdminSystemConfigItem> {
  return request<AdminSystemConfigItem>(
    `/api/admin/system-config/${encodeURIComponent(key)}`,
    {
      method: 'PUT',
      body: JSON.stringify({ value: systemConfigWireValue(value) }),
    }
  )
}

/**
 * 恢复默认：删掉库里的覆盖记录，回到 `.env` / 代码里的默认值。
 *
 * 后端返回 204、不返回新的 item，所以调用方拿不到「改完是什么样」，只能重取目录。
 */
export function resetSystemConfig(key: string): Promise<void> {
  return request<void>(`/api/admin/system-config/${encodeURIComponent(key)}`, {
    method: 'DELETE',
  })
}

// ---------------------------------------------------------------------
// 展示辅助
// ---------------------------------------------------------------------
/**
 * 把一次失败的请求翻译成可读文案。
 *
 * 只在**没有后端 detail** 时按状态码兜底；有 detail 时优先用它（后端已经写了中文
 * 业务说明，例如「停用的模型不能设为默认模型」）。
 */
export function describeAdminError(
  error: { status?: number; detail?: string } | unknown
): string {
  const status =
    typeof error === 'object' && error !== null
      ? (error as { status?: number }).status
      : undefined
  const detail =
    typeof error === 'object' && error !== null
      ? (error as { detail?: string }).detail
      : undefined

  if (detail && !/^forbidden$/i.test(detail.trim())) return detail

  switch (status) {
    case 401:
      return '登录已失效，请重新登录'
    case 403:
      return '权限不足（需要管理员或超级管理员）'
    case 404:
      return '目标不存在，可能已被其他管理员删除'
    default:
      return '操作失败，请稍后重试'
  }
}

/**
 * 组件层的统一错误文案。
 *
 * `AdminApiError.message` 已经过 `describeAdminError` 翻译，直接用它；网络故障没有
 * 状态码也没有 detail，走兜底文案——不要把 "Failed to fetch" 这种英文甩给用户。
 */
export function describeFailure(error: unknown): string {
  if (error instanceof AdminApiError) return error.message
  return describeAdminError(error)
}

/**
 * 同步结果的用户文案。
 *
 * 「新增 0 / 更新 0」对管理员没有信息量：他刚点完同步，需要知道上游到底给了多少、
 * 自己手动加的模型会不会被删。后端的策略是**只增不删**，这句必须写出来，否则
 * 「上游没返回它」会被理解成「它被删了」。
 */
export function describeProviderSync(result: ProviderSyncResult): string {
  if (result.fetched === 0) {
    return '同步完成：上游未返回任何模型；已保存的模型不会被删除。'
  }

  const parts = [`上游 ${result.fetched} 个`]
  if (result.created > 0) parts.push(`新增 ${result.created}`)
  if (result.updated > 0) parts.push(`更新 ${result.updated}`)
  if (result.created === 0 && result.updated === 0) parts.push('没有变化')

  const base = `同步完成：${parts.join('，')}；上游未返回的模型不会自动删除。`
  // 新模型默认不启用，这句必须说出来：不说的话，管理员会以为同步完就能用，
  // 而界面上这些模型是灰的，只能自己猜是没同步成功还是没启用。
  const newlyDisabled = result.created - (result.created_enabled ?? 0)
  if (newlyDisabled > 0) {
    return `${base}新增的 ${newlyDisabled} 个模型默认未启用，可在下方逐个打开或用「全部启用」。`
  }
  return base
}

/**
 * 按关键词过滤模型（`model_id` 与展示名都匹配，大小写不敏感）。
 *
 * 一个 LiteLLM 网关常常暴露几十上百个模型，后台把它们全部平铺时，找某个具体型号只能靠
 * 滚动与肉眼扫描——而管理动作（启停、设默认、编辑）恰恰都是「针对某一个模型」的。
 *
 * 空查询返回原数组（保持调用方的引用，避免无谓重渲染）。
 */
export function filterAdminModels<
  T extends { model_id: string; display_name: string },
>(models: readonly T[], query: string): readonly T[] {
  const needle = query.trim().toLowerCase()
  if (!needle) return models
  return models.filter(
    (model) =>
      model.model_id.toLowerCase().includes(needle) ||
      model.display_name.toLowerCase().includes(needle)
  )
}

/**
 * 计费口径合计：prompt + completion。
 *
 * `cache_read_tokens` 是 prompt 的子集，刻意不在这里：把它加进来会把同一段输入
 * 计两次。需要展示缓存时读原字段单列。
 */
export function billedTokenTotal(
  totals: Pick<AdminTokenTotals, 'prompt_tokens' | 'completion_tokens'>
): number {
  return totals.prompt_tokens + totals.completion_tokens
}

/**
 * token 总数的精确展示：千分位分隔（`1,234,567,890`），不缩写。
 *
 * 本月合计是账面数字，概览卡点开前后没有第二个地方补精度，缩写成 `1.2B` 会把
 * 「到底多少」丢掉。管理端现有的 `formatContextWindow` 是窗口量级的 K/M 缩写、
 * 口径不同，不复用。非有限/负数（取数形状不对时）返回占位符而非 NaN。
 */
export function formatTokenCount(value: number): string {
  if (!Number.isFinite(value) || value < 0) return '—'
  return Math.round(value).toLocaleString('en-US')
}

export function formatContextWindow(tokens: number | null): string {
  if (!tokens || tokens <= 0) return '窗口未知'
  if (tokens >= 1_000_000) return `${Math.round(tokens / 100_000) / 10}M 上下文`
  if (tokens >= 1_000) return `${Math.round(tokens / 1_000)}K 上下文`
  return `${tokens} 上下文`
}
