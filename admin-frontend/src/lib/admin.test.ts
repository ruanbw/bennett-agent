import { beforeEach, describe, expect, it, vi } from 'vitest'
import { pageWindow } from '../features/accounts/lib/pagination'
import {
  ADMIN_REQUEST_TIMEOUT_MS,
  ADMIN_TIMEOUT_MESSAGE,
  AdminApiError,
  billedTokenTotal,
  buildModelPayload,
  buildProviderPayload,
  clampUsersOffset,
  createProvider,
  CUSTOM_PRESET_KEY,
  deleteProvider,
  describeAdminError,
  describeFailure,
  describeProviderSync,
  filterAdminModels,
  formatContextWindow,
  formatTokenCount,
  getAdminUsageSummary,
  listProviders,
  listUsers,
  type ModelDraft,
  type ProviderDraft,
} from './admin'
import {
  MAX_MODEL_DISPLAY_NAME_CHARS,
  validateModelDraft,
  validateProviderDraft,
} from './schemas'

/**
 * `request()` 的超时只有把 `./api` 的 `apiFetch` 换掉才观察得到（断言「到底传了什么」）。
 * 用 `importOriginal` 只替换 `apiFetch`，其余（`readErrorDetail` 等）保持真实实现。
 */
const apiMock = vi.hoisted(() => ({ apiFetch: vi.fn() }))

vi.mock('./api', async (importOriginal) => {
  const actual = await importOriginal<typeof import('./api')>()
  return { ...actual, apiFetch: apiMock.apiFetch }
})

/** 表单草稿默认带前后空白：trim 是这些用例的主要断言对象之一。 */
function draft(overrides: Partial<ProviderDraft> = {}): ProviderDraft {
  return {
    name: '  DeepSeek  ',
    baseUrl: '  https://api.deepseek.com  ',
    presetKey: CUSTOM_PRESET_KEY,
    apiKey: '',
    enabled: true,
    clearApiKey: false,
    ...overrides,
  }
}

describe('validateProviderDraft', () => {
  it('合法草稿（含首尾空白）通过', () => {
    expect(validateProviderDraft(draft())).toBeNull()
  })

  it('名称不能为空', () => {
    expect(validateProviderDraft(draft({ name: '   ' }))).toEqual({
      field: 'name',
      message: '请填写名称',
    })
  })

  it('接口地址不能为空', () => {
    expect(validateProviderDraft(draft({ baseUrl: '  ' }))).toEqual({
      field: 'baseUrl',
      message: '请填写接口地址，或选择一个厂商预设',
    })
  })

  it('接口地址只接受 http(s)，与后端规则保持一致', () => {
    expect(
      validateProviderDraft(draft({ baseUrl: 'ftp://example.com' }))
    ).toEqual({
      field: 'baseUrl',
      message: '接口地址必须以 http:// 或 https:// 开头',
    })
    // 后端是大小写敏感的 startswith：本地不能放行一个服务端必拒的写法
    expect(
      validateProviderDraft(draft({ baseUrl: 'HTTPS://example.com' }))?.field
    ).toBe('baseUrl')
  })

  it('校验顺序：先名称、再地址（一次只提示第一条）', () => {
    expect(validateProviderDraft(draft({ name: '', baseUrl: '' }))?.field).toBe(
      'name'
    )
  })

  it('选了预设时地址可留空（后端用预设地址），填了仍要检查协议', () => {
    const presetDraft = draft({ presetKey: 'deepseek', baseUrl: '' })
    expect(validateProviderDraft(presetDraft)).toBeNull()
    expect(
      validateProviderDraft(
        draft({ presetKey: 'deepseek', baseUrl: 'ftp://mirror.example.com' })
      )?.field
    ).toBe('baseUrl')
  })

  it('厂商下拉还没选（空串）等同于自定义：地址必填', () => {
    expect(
      validateProviderDraft(draft({ presetKey: '', baseUrl: '' }))
    ).toEqual({
      field: 'baseUrl',
      message: '请填写接口地址，或选择一个厂商预设',
    })
  })
})

describe('clampUsersOffset', () => {
  it('总数不变时不动页码', () => {
    expect(clampUsersOffset(0, 20, 45)).toBe(0)
    expect(clampUsersOffset(20, 20, 45)).toBe(20)
    expect(clampUsersOffset(40, 20, 45)).toBe(40)
  })

  it('封禁最后一页的唯一用户后夹回最后一页', () => {
    // 21 个用户时第 2 页只有 1 个；封掉后总数 20，offset=20 越界
    expect(clampUsersOffset(20, 20, 20)).toBe(0)
  })

  it('总数变少但当前页仍存在时保留原页码', () => {
    expect(clampUsersOffset(20, 20, 39)).toBe(20)
  })

  it('空列表 / 非法分页大小回到第一页', () => {
    expect(clampUsersOffset(40, 20, 0)).toBe(0)
    expect(clampUsersOffset(40, 0, 100)).toBe(0)
    expect(clampUsersOffset(-20, 20, 100)).toBe(0)
  })
})

describe('describeProviderSync', () => {
  it('报出上游数量与新增/更新，并说明只增不删', () => {
    const text = describeProviderSync({ fetched: 7, created: 2, updated: 1 })

    expect(text).toContain('上游 7 个')
    expect(text).toContain('新增 2')
    expect(text).toContain('更新 1')
    expect(text).toContain('不会自动删除')
  })

  it('没有变化时明说「没有变化」，而不是只剩新增 0 / 更新 0', () => {
    const text = describeProviderSync({ fetched: 5, created: 0, updated: 0 })

    expect(text).toContain('上游 5 个')
    expect(text).toContain('没有变化')
    expect(text).not.toContain('新增 0')
  })

  it('新增的模型默认未启用时，明确告诉管理员要手动打开', () => {
    // 不说这句，管理员看到刚同步出来的模型是灰的，只能自己猜是「没同步成功」还是「没启用」。
    const text = describeProviderSync({ fetched: 7, created: 2, updated: 0 })

    expect(text).toContain('新增的 2 个模型默认未启用')
    expect(text).toContain('全部启用')
  })

  it('显式开启 enable_new 时不提「未启用」', () => {
    const text = describeProviderSync({
      fetched: 7,
      created: 2,
      updated: 0,
      created_enabled: 2,
    })

    expect(text).not.toContain('默认未启用')
  })

  it('上游返回空列表时提醒已保存模型不会被删', () => {
    const text = describeProviderSync({ fetched: 0, created: 0, updated: 0 })

    expect(text).toContain('上游未返回任何模型')
    expect(text).toContain('不会被删除')
  })
})

describe('validateModelDraft / buildModelPayload', () => {
  const modelDraft = (overrides: Partial<ModelDraft> = {}): ModelDraft => ({
    displayName: '  DeepSeek V4  ',
    contextWindow: '128000',
    maxOutputTokens: '',
    reasoning: true,
    minRole: 'user',
    supportsVision: null,
    ...overrides,
  })

  it('名称必填，超长按码点拒绝', () => {
    expect(validateModelDraft(modelDraft({ displayName: '   ' }))).toEqual({
      field: 'displayName',
      message: '请填写显示名称',
    })
    expect(
      validateModelDraft(modelDraft({ displayName: '长'.repeat(201) }))?.field
    ).toBe('displayName')
  })

  it('token 上限可留空，填了就必须是正整数', () => {
    expect(
      validateModelDraft(modelDraft({ contextWindow: '', maxOutputTokens: '' }))
    ).toBeNull()
    expect(
      validateModelDraft(modelDraft({ contextWindow: '0' }))
    ).toMatchObject({
      field: 'contextWindow',
    })
    expect(
      validateModelDraft(modelDraft({ maxOutputTokens: '1.5' }))
    ).toMatchObject({
      field: 'maxOutputTokens',
    })
    expect(validateModelDraft(modelDraft({ contextWindow: '-1' }))?.field).toBe(
      'contextWindow'
    )
  })

  it('请求体 trim 名称，空白上限转成 null', () => {
    const payload = buildModelPayload(
      modelDraft({
        displayName: '  DeepSeek V4  ',
        contextWindow: ' 128000 ',
        maxOutputTokens: '',
      })
    )

    expect(payload).toEqual({
      display_name: 'DeepSeek V4',
      context_window: 128000,
      max_output_tokens: null,
      reasoning: true,
      min_role: 'user',
      supports_vision: null,
    })
  })

  it('角色门槛与图片能力随请求体发送（未知保持 null，不被压成 false）', () => {
    const payload = buildModelPayload(
      modelDraft({ minRole: 'admin', supportsVision: false })
    )

    expect(payload.min_role).toBe('admin')
    expect(payload.supports_vision).toBe(false)
  })

  it('推理能力未知（null）原样随请求体发送，不被压成 false', () => {
    expect(
      buildModelPayload(modelDraft({ reasoning: null })).reasoning
    ).toBeNull()
  })

  it('非法可用角色被 zod 拦下并指向 minRole 字段', () => {
    expect(
      validateModelDraft({ ...modelDraft(), minRole: 'root' })?.field
    ).toBe('minRole')
  })
})

describe('buildProviderPayload', () => {
  it('创建时 apiKey 为空就不发 api_key 字段', () => {
    const payload = buildProviderPayload(draft(), 'create')

    expect(payload).not.toHaveProperty('api_key')
    expect(payload).toEqual({
      name: 'DeepSeek',
      base_url: 'https://api.deepseek.com',
      enabled: true,
    })
  })

  it('创建时 apiKey 非空则带上，并去掉首尾空白', () => {
    const payload = buildProviderPayload(
      draft({ apiKey: '  sk-abc123  ' }),
      'create'
    )

    expect(payload.api_key).toBe('sk-abc123')
    expect(payload.name).toBe('DeepSeek')
    expect(payload.base_url).toBe('https://api.deepseek.com')
  })

  it('编辑时 apiKey 为空表示「不修改」：请求体里没有 api_key', () => {
    const payload = buildProviderPayload(draft({ apiKey: '   ' }), 'edit')

    expect(payload).not.toHaveProperty('api_key')
    expect(payload.enabled).toBe(true)
  })

  it('编辑时地址留空也表示「不修改」：请求体里没有 base_url', () => {
    const payload = buildProviderPayload(draft({ baseUrl: '   ' }), 'edit')

    // 后端 `ProviderUpdate.base_url` 是 `min_length=1`：发空串会 422，不带键才是「保持原值」。
    expect(payload).not.toHaveProperty('base_url')
    expect(payload.name).toBe('DeepSeek')
  })

  it('编辑时勾选清除密钥就发空串（后端据此清空已保存的值）', () => {
    const payload = buildProviderPayload(
      draft({ apiKey: 'sk-ignored', clearApiKey: true }),
      'edit'
    )

    expect(payload.api_key).toBe('')
  })

  it('编辑时输入了新密钥则发新值', () => {
    const payload = buildProviderPayload(draft({ apiKey: ' sk-new ' }), 'edit')

    expect(payload.api_key).toBe('sk-new')
  })

  it('enabled 原样透传（false 不能被当成「未设置」丢掉）', () => {
    const payload = buildProviderPayload(draft({ enabled: false }), 'edit')

    expect(payload.enabled).toBe(false)
  })

  it('编辑时把已保存的 extra_headers 原样回传（换 Base URL 的凭据表态守卫需要）', () => {
    const extraHeaders = { 'anthropic-version': '2023-06-01' }
    const payload = buildProviderPayload(
      draft({ baseUrl: 'https://new.example.com/v1', extraHeaders }),
      'edit'
    )

    expect(payload.extra_headers).toEqual(extraHeaders)
  })

  it('没有 extra_headers 时不发该字段（创建时不能拿空对象覆盖预设的固定头）', () => {
    expect(buildProviderPayload(draft(), 'create')).not.toHaveProperty(
      'extra_headers'
    )
  })

  it('创建时选了预设就带 preset_key；地址留空则整个字段不发', () => {
    const payload = buildProviderPayload(
      draft({ presetKey: 'deepseek', name: '  DeepSeek  ', baseUrl: '  ' }),
      'create'
    )

    expect(payload.preset_key).toBe('deepseek')
    expect(payload).not.toHaveProperty('base_url')
    expect(payload.name).toBe('DeepSeek')
  })

  it('创建时选了预设但改了地址，两个都发（代理/镜像场景）', () => {
    const payload = buildProviderPayload(
      draft({
        presetKey: 'deepseek',
        baseUrl: ' https://mirror.example.com/v1 ',
      }),
      'create'
    )

    expect(payload.preset_key).toBe('deepseek')
    expect(payload.base_url).toBe('https://mirror.example.com/v1')
  })

  it('自定义提供商不带 preset_key，地址必发', () => {
    const payload = buildProviderPayload(draft(), 'create')

    expect(payload).not.toHaveProperty('preset_key')
    expect(payload.base_url).toBe('https://api.deepseek.com')
  })

  it('厂商下拉还没选（空串）不带 preset_key：空串不能原样发给后端', () => {
    const payload = buildProviderPayload(draft({ presetKey: '' }), 'create')

    expect(payload).not.toHaveProperty('preset_key')
  })

  it('编辑时不发 preset_key（预设只在创建时生效）', () => {
    const payload = buildProviderPayload(
      draft({ presetKey: 'deepseek' }),
      'edit'
    )

    expect(payload).not.toHaveProperty('preset_key')
    expect(payload.base_url).toBe('https://api.deepseek.com')
  })
})

describe('describeAdminError', () => {
  it('403 翻译成权限提示（不再只提「超级管理员」：admin 也能进后台，但部分动作不行）', () => {
    expect(describeAdminError({ status: 403 })).toBe(
      '权限不足（需要管理员或超级管理员）'
    )
  })

  it('框架自带的 "Forbidden" 不算业务说明，同样翻译成权限提示', () => {
    expect(describeAdminError({ status: 403, detail: 'Forbidden' })).toBe(
      '权限不足（需要管理员或超级管理员）'
    )
  })

  it('后端中文 detail 原样返回', () => {
    const detail = '停用的模型不能设为默认模型'
    expect(describeAdminError({ status: 400, detail })).toBe(detail)
  })

  it('404 有专门文案', () => {
    expect(describeAdminError({ status: 404 })).toBe(
      '目标不存在，可能已被其他管理员删除'
    )
  })

  it('未知错误走兜底文案', () => {
    expect(describeAdminError({})).toBe('操作失败，请稍后重试')
    expect(describeAdminError(new Error('boom'))).toBe('操作失败，请稍后重试')
  })
})

describe('describeFailure', () => {
  it('AdminApiError 直接使用已翻译的文案', () => {
    expect(
      describeFailure(new AdminApiError('停用的模型不能设为默认模型', 400))
    ).toBe('停用的模型不能设为默认模型')
  })

  it('网络层异常没有状态码，走兜底文案而不是英文原文', () => {
    expect(describeFailure(new TypeError('Failed to fetch'))).toBe(
      '操作失败，请稍后重试'
    )
  })
})

describe('formatContextWindow', () => {
  it('窗口未知时给出可读占位', () => {
    expect(formatContextWindow(null)).toBe('窗口未知')
    expect(formatContextWindow(0)).toBe('窗口未知')
  })

  it('千级窗口按 K 展示', () => {
    expect(formatContextWindow(128_000)).toBe('128K 上下文')
    expect(formatContextWindow(8_192)).toBe('8K 上下文')
  })

  it('百万级窗口按 M 展示', () => {
    expect(formatContextWindow(1_000_000)).toBe('1M 上下文')
    expect(formatContextWindow(2_000_000)).toBe('2M 上下文')
  })
})

describe('filterAdminModels', () => {
  const models = [
    {
      model_id: 'auto/deepseek-v4.1-flash',
      display_name: 'DeepSeek V4.1 Flash',
    },
    { model_id: 'workbuddy/gpt-4o', display_name: 'GPT-4o' },
    { model_id: 'auto/claude-sonnet-4', display_name: 'Claude Sonnet 4' },
  ]

  it('空查询原样返回（同一引用，不触发无谓重渲染）', () => {
    expect(filterAdminModels(models, '   ')).toBe(models)
  })

  it('同时匹配 model_id 与展示名，大小写不敏感', () => {
    expect(
      filterAdminModels(models, 'deepseek').map((m) => m.display_name)
    ).toEqual(['DeepSeek V4.1 Flash'])
    expect(filterAdminModels(models, 'GPT-4O').map((m) => m.model_id)).toEqual([
      'workbuddy/gpt-4o',
    ])
    expect(filterAdminModels(models, 'auto/').map((m) => m.model_id)).toEqual([
      'auto/deepseek-v4.1-flash',
      'auto/claude-sonnet-4',
    ])
  })

  it('没有匹配时返回空数组，而不是原列表', () => {
    expect(filterAdminModels(models, '不存在')).toEqual([])
  })
})

describe('pageWindow', () => {
  it('页数少时全列', () => {
    expect(pageWindow(1, 1)).toEqual([1])
    expect(pageWindow(2, 5)).toEqual([1, 2, 3, 4, 5])
  })

  it('页数多时保留首尾与当前页附近，断档由调用方渲染省略号', () => {
    expect(pageWindow(1, 20)).toEqual([1, 2, 3, 20])
    expect(pageWindow(10, 20)).toEqual([1, 8, 9, 10, 11, 12, 20])
    expect(pageWindow(20, 20)).toEqual([1, 18, 19, 20])
  })

  it('页数为 0 时返回空（不产生一个不存在的第 1 页）', () => {
    expect(pageWindow(1, 0)).toEqual([])
  })
})

describe('providerDraftSchema（zod）', () => {
  it('选了预设时地址可留空', () => {
    expect(
      validateProviderDraft(draft({ baseUrl: '', presetKey: 'deepseek_cn' }))
    ).toBeNull()
  })

  it('自定义地址必须 http(s)，大小写敏感', () => {
    expect(validateProviderDraft(draft({ baseUrl: '' }))?.field).toBe('baseUrl')
    expect(
      validateProviderDraft(draft({ baseUrl: 'HTTPS://x.dev' }))?.message
    ).toContain('http://')
  })
})

describe('modelDraftSchema（zod）', () => {
  it('两个上限留空合法', () => {
    expect(
      validateModelDraft({
        displayName: '模型',
        contextWindow: '',
        maxOutputTokens: '',
        reasoning: false,
        minRole: 'user',
        supportsVision: null,
      })
    ).toBeNull()
  })

  it('非正整数被拦下，且指向具体字段', () => {
    expect(
      validateModelDraft({
        displayName: '模型',
        contextWindow: '12a',
        maxOutputTokens: '',
        reasoning: false,
        minRole: 'user',
        supportsVision: null,
      })
    ).toEqual({
      field: 'contextWindow',
      message: '上下文窗口必须是 4096–10 000 000 之间的整数，或留空',
    })
  })

  it('名称超长按字符数（不是字节数）判断', () => {
    const long = '模'.repeat(MAX_MODEL_DISPLAY_NAME_CHARS + 1)
    expect(
      validateModelDraft({
        displayName: long,
        contextWindow: '',
        maxOutputTokens: '',
        reasoning: false,
        minRole: 'user',
        supportsVision: null,
      })?.field
    ).toBe('displayName')
  })
})

describe('clampUsersOffset / 分页越界的实际场景', () => {
  it('封掉最后一页最后一人后，offset 被夹回上一页而不是留在空页', () => {
    // 21 人、每页 20：第 2 页只剩 1 人（offset=20）
    expect(clampUsersOffset(20, 20, 21)).toBe(20)
    // 把他封掉 → total 变 20，原来的 offset=20 已越界
    expect(clampUsersOffset(20, 20, 20)).toBe(0)
  })

  it('总数归零时回到第一页（不是负数）', () => {
    expect(clampUsersOffset(20, 20, 0)).toBe(0)
  })

  it('页码由夹过的 offset 推导，与请求用的 offset 一致', () => {
    const pageSize = 20
    const total = 20
    const requested = 20 // 管理员原本停在第 2 页
    const clamped = clampUsersOffset(requested, pageSize, total)
    expect(Math.floor(clamped / pageSize)).toBe(0)
  })
})

describe('管理端请求超时', () => {
  beforeEach(() => {
    apiMock.apiFetch.mockReset()
  })

  /** 一次成功的 JSON 响应：`request()` 会读 `status` 与 `json()`。 */
  const jsonResponse = (body: unknown) =>
    new Response(JSON.stringify(body), {
      status: 200,
      headers: { 'content-type': 'application/json' },
    })

  it('读接口把 ADMIN_REQUEST_TIMEOUT_MS 传给 apiFetch（否则反代挂住时面板永久 loading）', async () => {
    apiMock.apiFetch.mockResolvedValue(jsonResponse([]))

    await listProviders()

    expect(apiMock.apiFetch).toHaveBeenCalledTimes(1)
    const [path, init] = apiMock.apiFetch.mock.calls[0]
    expect(path).toBe('/api/admin/providers')
    expect(init.timeoutMs).toBe(ADMIN_REQUEST_TIMEOUT_MS)
  })

  it('写接口（POST/PATCH/DELETE）同样带超时，且保留既有的请求体与头部处理', async () => {
    apiMock.apiFetch.mockResolvedValue(jsonResponse({ id: 'p1' }))

    await createProvider({
      name: 'DeepSeek',
      base_url: 'https://api.deepseek.com',
    })

    const [path, init] = apiMock.apiFetch.mock.calls[0]
    expect(path).toBe('/api/admin/providers')
    expect(init.method).toBe('POST')
    expect(init.timeoutMs).toBe(ADMIN_REQUEST_TIMEOUT_MS)
    expect(init.headers).toMatchObject({ 'Content-Type': 'application/json' })

    apiMock.apiFetch.mockReset()
    apiMock.apiFetch.mockResolvedValue(new Response(null, { status: 204 }))
    await deleteProvider('p1')

    const [deletePath, deleteInit] = apiMock.apiFetch.mock.calls[0]
    expect(deletePath).toBe('/api/admin/providers/p1')
    expect(deleteInit.method).toBe('DELETE')
    expect(deleteInit.timeoutMs).toBe(ADMIN_REQUEST_TIMEOUT_MS)
  })

  it('带查询串的接口也带超时', async () => {
    apiMock.apiFetch.mockResolvedValue(
      jsonResponse({ items: [], total: 0, limit: 20, offset: 0 })
    )

    await listUsers({ query: 'ab', status: 'active', limit: 20, offset: 20 })

    const [path, init] = apiMock.apiFetch.mock.calls[0]
    expect(path).toBe(
      '/api/admin/users?query=ab&status=active&limit=20&offset=20'
    )
    expect(init.timeoutMs).toBe(ADMIN_REQUEST_TIMEOUT_MS)
  })

  it('超时被翻成可读的中文提示，而不是原始 DOMException / Failed to fetch', async () => {
    apiMock.apiFetch.mockRejectedValue(
      new DOMException('signal timed out', 'TimeoutError')
    )

    await expect(listProviders()).rejects.toMatchObject({
      name: 'AdminApiError',
      status: 408,
      message: ADMIN_TIMEOUT_MESSAGE,
    })
    // 面板统一走 describeFailure：AdminApiError 直接展示它自己的文案
    await expect(listProviders().catch(describeFailure)).resolves.toBe(
      ADMIN_TIMEOUT_MESSAGE
    )
    expect(ADMIN_TIMEOUT_MESSAGE).toContain('超时')
  })

  it('AbortError 同样按超时处理（部分浏览器把中止报成 AbortError）', async () => {
    apiMock.apiFetch.mockRejectedValue(
      new DOMException('aborted', 'AbortError')
    )

    await expect(listProviders().catch(describeFailure)).resolves.toBe(
      ADMIN_TIMEOUT_MESSAGE
    )
  })

  it('普通网络故障原样上抛，不被误标成超时（两种情况该给的下一步不同）', async () => {
    const boom = new TypeError('Failed to fetch')
    apiMock.apiFetch.mockRejectedValue(boom)

    await expect(listProviders()).rejects.toBe(boom)
  })
})

describe('本月用量汇总（getAdminUsageSummary / billedTokenTotal / formatTokenCount）', () => {
  const jsonResponse = (body: unknown) =>
    new Response(JSON.stringify(body), {
      status: 200,
      headers: { 'content-type': 'application/json' },
    })

  it('打到 /api/admin/usage/summary（不带 month，窗口由后端默认当前月），并带统一超时', async () => {
    apiMock.apiFetch.mockReset()
    apiMock.apiFetch.mockResolvedValue(
      jsonResponse({
        month: '2026-12',
        prompt_tokens: 1000,
        completion_tokens: 250,
        cache_read_tokens: 400,
        turns: 3,
        by_model: [],
        by_user: [],
      })
    )

    const summary = await getAdminUsageSummary()

    expect(summary.month).toBe('2026-12')
    expect(summary.by_user).toEqual([])
    const [path, init] = apiMock.apiFetch.mock.calls[0]
    expect(path).toBe('/api/admin/usage/summary')
    expect(init.timeoutMs).toBe(ADMIN_REQUEST_TIMEOUT_MS)
  })

  it('计费合计只算 prompt + completion：缓存子集不重复计入主数字', () => {
    const totals = {
      prompt_tokens: 1000,
      completion_tokens: 250,
      cache_read_tokens: 400,
    }

    // 1250 而不是 1650：缓存命中已含在 prompt 里，再加就是同一段输入算两次钱
    expect(billedTokenTotal(totals)).toBe(1250)
  })

  it('formatTokenCount 精确千分位：大数不缩写、0 原样', () => {
    expect(formatTokenCount(0)).toBe('0')
    expect(formatTokenCount(999)).toBe('999')
    expect(formatTokenCount(1_000)).toBe('1,000')
    expect(formatTokenCount(1_234_567_890)).toBe('1,234,567,890')
  })

  it('formatTokenCount 对坏值给占位符而不是 NaN（形状不对时概览卡降级为 —）', () => {
    expect(formatTokenCount(Number.NaN)).toBe('—')
    expect(formatTokenCount(Number.POSITIVE_INFINITY)).toBe('—')
    expect(formatTokenCount(-1)).toBe('—')
  })

  it('合计与格式化衔接：十亿级全站账本从求和到显示一条链路', () => {
    const total = billedTokenTotal({
      prompt_tokens: 1_000_000_000,
      completion_tokens: 234_567_890,
    })

    expect(formatTokenCount(total)).toBe('1,234,567,890')
  })
})
