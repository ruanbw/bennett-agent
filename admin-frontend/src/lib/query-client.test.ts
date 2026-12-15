import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { AdminApiError } from './admin'
import {
  clearQueriesForIdentityChange,
  createQueryClient,
  createUnauthorizedHandler,
  setMutationErrorHandler,
  setUnauthorizedHandler,
} from './query-client'

/**
 * 401 与 403 的分流。
 *
 * 旧行为：两者都渲染成面板里的「加载失败 + 重试」，而 401 点重试必然再吃一次 401——
 * 界面唯一给出的动作恰恰是没用动作。这里钉住的是「谁触发全局失效、谁不触发」以及
 * 「401 不重试」。
 *
 * 每个用例新建一个 client：单例在用例之间共享缓存，上一条的失败结果会被下一条读到。
 */
const onUnauthorized = vi.fn()

beforeEach(() => {
  onUnauthorized.mockClear()
  setUnauthorizedHandler(onUnauthorized)
})

afterEach(() => {
  setUnauthorizedHandler(null)
})

/** 用给定的错误跑一次查询，返回 queryFn 的调用次数（重试次数 = 次数 - 1）。 */
async function failWith(
  status: number,
  client = createQueryClient()
): Promise<number> {
  const queryFn = vi.fn(() =>
    Promise.reject(new AdminApiError(`HTTP ${status}`, status))
  )

  await expect(
    // retryDelay 归零：这里关心的是重试**几次**，不是退避曲线
    client.fetchQuery({ queryKey: ['probe', status], queryFn, retryDelay: 0 })
  ).rejects.toBeInstanceOf(AdminApiError)

  return queryFn.mock.calls.length
}

/** 往 cache 里放两条「上一个账号」的数据：面板里真正会串号的就是这两项。 */
async function seedPreviousAccount(
  client = createQueryClient()
): Promise<void> {
  await client.fetchQuery({
    queryKey: ['admin', 'users'],
    queryFn: async () => [{ email: 'previous@example.com' }],
  })
  await client.fetchQuery({
    queryKey: ['admin', 'providers'],
    queryFn: async () => [{ fingerprint: 'sk-live-…abcd' }],
  })
}

describe('QueryCache 的错误分流', () => {
  it('401 触发全局失效：凭据没了，只有重新认证能救', async () => {
    await failWith(401)

    expect(onUnauthorized).toHaveBeenCalledTimes(1)
  })

  it('403 不触发全局失效：权限不够不是「未登录」，踢回登录页也没用', async () => {
    await failWith(403)

    expect(onUnauthorized).not.toHaveBeenCalled()
  })

  it('401 不重试：拿同一套失效凭据再试只会再吃一次 401', async () => {
    const calls = await failWith(401)

    expect(calls).toBe(1)
  })

  it('其他失败照旧重试一次，且不把人踢回登录页', async () => {
    const calls = await failWith(500)

    expect(calls).toBe(2)
    expect(onUnauthorized).not.toHaveBeenCalled()
  })
})

/**
 * 掉线 / 换账号时的缓存清理。
 *
 * 缺陷：`queryClient.clear()` 只在登出里，401 掉线这条路径不清。同机换账号登录后，
 * `['admin','users']` / `['admin','providers']` 在 15s staleTime 内仍然命中，面板先
 * 渲染上一个账号的邮箱列表与密钥指纹。
 */
describe('主体变化时清空 query cache', () => {
  it('createUnauthorizedHandler 先清缓存再探测会话', async () => {
    const client = createQueryClient()
    await seedPreviousAccount(client)
    expect(client.getQueryData(['admin', 'users'])).toBeDefined()

    // 探测开始时缓存必须已经是空的：那一刻路由可能已经切到登录页，用户点「登录」
    // 之后就再也不会有第二次清理机会
    let cachedAtProbe = -1
    const probe = vi.fn(() => {
      cachedAtProbe = client.getQueryCache().getAll().length
    })

    createUnauthorizedHandler(client, probe)()

    expect(probe).toHaveBeenCalledTimes(1)
    expect(cachedAtProbe).toBe(0)
    expect(client.getQueryCache().getAll()).toHaveLength(0)
    expect(client.getQueryData(['admin', 'users'])).toBeUndefined()
    expect(client.getQueryData(['admin', 'providers'])).toBeUndefined()
  })

  it('401 真的走到注册的处理器上时缓存被清、也没有在 onError 里抛错', async () => {
    const client = createQueryClient()
    await seedPreviousAccount(client)
    const probe = vi.fn()
    // 与 App.tsx 完全同一条装配路径（单例换成本用例的 client）
    setUnauthorizedHandler(createUnauthorizedHandler(client, probe))

    await failWith(401, client)

    expect(probe).toHaveBeenCalledTimes(1)
    expect(client.getQueryData(['admin', 'providers'])).toBeUndefined()
  })

  it('clearQueriesForIdentityChange 只在邮箱变化时清（换账号 / 掉线归零）', async () => {
    const client = createQueryClient()
    await seedPreviousAccount(client)

    // 同一个人：不清，面板不必白重取一次
    expect(
      clearQueriesForIdentityChange(client, 'a@example.com', 'a@example.com')
    ).toBe(false)
    expect(client.getQueryData(['admin', 'users'])).toBeDefined()

    // 换账号（a → b）：必须清
    expect(
      clearQueriesForIdentityChange(client, 'a@example.com', 'b@example.com')
    ).toBe(true)
    expect(client.getQueryData(['admin', 'users'])).toBeUndefined()

    // 掉线归零（b → null）同样要清：接下来登录的是谁都还不知道
    await seedPreviousAccount(client)
    expect(clearQueriesForIdentityChange(client, 'b@example.com', null)).toBe(
      true
    )
    expect(client.getQueryData(['admin', 'providers'])).toBeUndefined()
  })

  it('首次拿到身份（null → 邮箱）也算主体变化：启动探测时缓存本来就该是空的', () => {
    const client = createQueryClient()

    expect(clearQueriesForIdentityChange(client, null, 'a@example.com')).toBe(
      true
    )
    // 一直是未登录：没有主体变化，不做无谓清理
    expect(clearQueriesForIdentityChange(client, null, null)).toBe(false)
  })
})

describe('启动时接上 mutation 错误提示', () => {
  it('不抹掉查询默认策略：staleTime 与 401/403/404 不重试仍在', async () => {
    const client = createQueryClient()
    const onError = vi.fn()

    // main.tsx 的启动接线：setDefaultOptions 只传 mutations 会把整份默认值换掉
    setMutationErrorHandler(client, onError)

    const defaults = client.getDefaultOptions()
    expect(defaults.queries?.staleTime).toBe(15_000)
    expect(defaults.mutations?.retry).toBe(false)
    expect(defaults.mutations?.onError).toBe(onError)

    // retry 逻辑同样保留：404 不重试，500 仍重试一次
    expect(await failWith(404, client)).toBe(1)
    expect(await failWith(500, client)).toBe(2)
  })
})
