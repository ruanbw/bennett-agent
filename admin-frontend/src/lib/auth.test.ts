import { afterEach, describe, expect, it, vi } from 'vitest'
import { login, logout, verifyMfa, type AuthUser } from './auth'

interface StubResponse {
  status?: number
  /** JSON 响应体；204 等空响应不传。 */
  body?: unknown
  /** 直接让 fetch 抛错，模拟网络故障 / 超时。 */
  error?: Error
}

/**
 * 记录每次调用的 (url, init)，并按预设序列返回响应（序列用完后重复最后一项）。
 *
 * 登录的关键行为是「探测了几次」，所以这里同时记录调用列表；用真实 `Response`
 * 是为了让 `response.json()` 抛错/解析的行为与浏览器一致（204 没有 body）。
 */
function stubFetch(...responses: StubResponse[]) {
  const calls: Array<{ url: string; init: RequestInit | undefined }> = []
  let index = 0
  const fetchMock = vi.fn(
    async (url: string | URL | Request, init?: RequestInit) => {
      const preset = responses[Math.min(index, responses.length - 1)] ?? {}
      index += 1
      calls.push({ url: String(url), init })
      if (preset.error) throw preset.error
      return new Response(
        preset.body === undefined ? null : JSON.stringify(preset.body),
        {
          status: preset.status ?? 204,
          headers:
            preset.body === undefined
              ? undefined
              : { 'content-type': 'application/json' },
        }
      )
    }
  )
  vi.stubGlobal('fetch', fetchMock)
  return { fetchMock, calls }
}

const user: AuthUser = {
  id: 'u1',
  email: 'admin@example.com',
  is_active: true,
  is_superuser: true,
  is_verified: true,
  role: 'admin',
}

afterEach(() => {
  vi.unstubAllGlobals()
})

describe('login', () => {
  it('200 + mfa_required 时返回半程令牌，且**不**探测 /me（此时还没有会话）', async () => {
    const { fetchMock, calls } = stubFetch({
      status: 200,
      body: { mfa_required: true, mfa_token: 'tok.mfa.value' },
    })

    await expect(login('admin@example.com', 'hunter2hunter2')).resolves.toEqual(
      {
        ok: true,
        mfaRequired: true,
        mfaToken: 'tok.mfa.value',
      }
    )

    // 只有登录请求一次；提前探测 /me 会拿到 401，把「需要验证码」误判成登录失败
    expect(fetchMock).toHaveBeenCalledTimes(1)
    expect(calls[0].url).toBe('/api/auth/login')
  })

  it('204 仍是常规成功路径：继续探测 /me 并返回用户', async () => {
    const { calls } = stubFetch({ status: 204 }, { status: 200, body: user })

    await expect(login('admin@example.com', 'hunter2hunter2')).resolves.toEqual(
      { ok: true, user }
    )

    expect(calls.map((call) => call.url)).toEqual([
      '/api/auth/login',
      '/api/auth/me',
    ])
  })

  it('认不出的 2xx 落回既有口径：探测 /me，而不是当成 MFA', async () => {
    stubFetch({ status: 200, body: {} }, { status: 200, body: user })

    await expect(login('admin@example.com', 'hunter2hunter2')).resolves.toEqual(
      { ok: true, user }
    )
  })

  it('凭据错误保持 credentials 阶段与既有文案', async () => {
    stubFetch({ status: 401, body: { detail: 'LOGIN_BAD_CREDENTIALS' } })

    await expect(login('admin@example.com', 'wrong-password')).resolves.toEqual(
      {
        ok: false,
        stage: 'credentials',
        message: '邮箱或密码错误',
      }
    )
  })
})

describe('verifyMfa', () => {
  it('发 JSON {mfa_token, code}（验证码净化为纯数字），成功后探测 /me 并返回用户', async () => {
    const { calls } = stubFetch({ status: 204 }, { status: 200, body: user })

    await expect(verifyMfa('tok.mfa.value', '123 456')).resolves.toEqual({
      ok: true,
      user,
    })

    expect(calls[0].url).toBe('/api/auth/mfa/verify')
    expect(calls[0].init?.method).toBe('POST')
    expect(calls[0].init?.headers).toMatchObject({
      'Content-Type': 'application/json',
    })
    expect(JSON.parse(String(calls[0].init?.body))).toEqual({
      mfa_token: 'tok.mfa.value',
      code: '123456',
    })
    expect(calls[1].url).toBe('/api/auth/me')
  })

  it('401 统一翻成「验证码不正确或登录已过期」，不再探测 /me', async () => {
    const { fetchMock } = stubFetch({
      status: 401,
      body: { detail: 'LOGIN_BAD_CREDENTIALS' },
    })

    await expect(verifyMfa('tok', '000000')).resolves.toEqual({
      ok: false,
      message: '验证码不正确或登录已过期，请重试或重新登录',
    })
    expect(fetchMock).toHaveBeenCalledTimes(1)
  })

  it('网络失败复用连接错误文案', async () => {
    stubFetch({ error: new DOMException('timed out', 'TimeoutError') })

    await expect(verifyMfa('tok', '123456')).resolves.toEqual({
      ok: false,
      message: '请求超时，请检查网络后重试',
    })
  })

  it('verify 成功但 /me 仍 401 时按会话未建立处理', async () => {
    stubFetch({ status: 204 }, { status: 401, body: {} })

    await expect(verifyMfa('tok', '123456')).resolves.toEqual({
      ok: false,
      message: '登录未生效，请检查浏览器是否接受 cookie',
    })
  })
})

describe('logout', () => {
  it('用 POST 调用 /api/auth/logout，204 视为登出成功', async () => {
    const { calls } = stubFetch({ status: 204 })

    await expect(logout()).resolves.toEqual({ ok: true })

    expect(calls).toHaveLength(1)
    expect(calls[0].url).toBe('/api/auth/logout')
    // 服务端的 /logout 只注册了 POST：不带 method 的 apiFetch 默认 GET，会吃 405
    expect(calls[0].init?.method).toBe('POST')
  })
})
