/**
 * 认证接口客户端与认证动作编排。
 *
 * 只做「调用 + 归一化结果 + 时序编排」，不持有 React 状态——状态在 `use-auth.ts`。
 * 放在 lib 层是为了能直接测：本仓库的 vitest 跑在 node 环境，没有 DOM。
 *
 * 后端对应实现：`app/api/auth.py`。
 */

import { clearAllLocalData } from '../db';
import { apiFetch, bumpAuthEpoch, readErrorDetail } from './api';
import { MIN_PASSWORD_LENGTH } from './constants';
import { sanitizeTotpCode } from './mfa';
import { abortAllRuns } from './chat-runs';
import { flushPending, stopSync } from './sync/engine';
import { clearComposerDrafts } from './composer-draft';

/** 当前登录用户。字段与后端 `UserRead` 对齐（snake_case 是线上契约）。 */
export interface AuthUser {
  id: string;
  email: string;
  is_active: boolean;
  is_superuser: boolean;
  is_verified: boolean;
  /**
   * 角色：`user` / `admin` / `superadmin`（见后端 `app/roles.py`），后端鉴权只读它；
   * `is_superuser` 只是它 `>= admin` 的派生镜像。管理后台的权限判断在
   * `admin-frontend/src/lib/auth.ts`。
   */
  role: string;
  /**
   * 是否已启用 TOTP 两步验证。服务端 `/api/auth/me` 现在恒返回该字段；声明为可选只是兼容
   * 旧响应与测试替身对象（缺失按未启用，与后端默认关同口径，见 `readTotpEnabled`）。
   */
  totp_enabled?: boolean;
}

/**
 * 角色的展示名（设置页「账号」区用）。
 *
 * 角色的**判断**逻辑在管理后台（`admin-frontend/src/lib/auth.ts`）；用户端只需要
 * 把自己的角色念出来，所以这里只有一张标签表，没有权限判断。
 */
export const ROLE_LABELS: Record<string, string> = {
  user: '普通用户',
  admin: '管理员',
  superadmin: '超级管理员',
};

export type AuthResult = { ok: true } | { ok: false; message: string };

/**
 * 认证请求超时。
 *
 * 没有超时的话：启动探测挂在半路会让登录页永远停在 loading，登录请求挂起会让按钮
 * 永远禁用（连重试的入口都没有）。15s 够慢网络下的表单提交，又不至于像卡死。
 */
export const AUTH_TIMEOUT_MS = 15_000;

/** 服务器不可达（网络故障、5xx、超时）时的统一提示：与「未登录」是两回事。 */
export const SERVER_UNREACHABLE_MESSAGE = '无法连接服务器，请检查网络后重试';

/** 请求超时（AbortSignal.timeout 触发）时的提示。 */
export const REQUEST_TIMEOUT_MESSAGE = '请求超时，请检查网络后重试';

/** 登出请求两次都没成功：本地已退出，但服务端会话可能仍然有效。 */
export const LOGOUT_UNCONFIRMED_MESSAGE =
  '登出未确认：服务端会话可能仍有效，共享设备请关闭浏览器后重试';

/** 账号已创建、但紧接着的自动登录没成功时给用户的下一步指示。 */
export const REGISTER_LOGIN_FAILED_MESSAGE = '注册已提交，请尝试直接登录';

/**
 * 密码最小长度（定义在 constants，这里再导出以保持既有 import 路径）。
 *
 * 前端校验只是为了**即时反馈**，不是安全边界——真正的校验必须在服务端，因为
 * 客户端的一切都可以绕过。两边都留着是有意的：前端给体验，后端给保证。
 */
export { MIN_PASSWORD_LENGTH };

/** 判断一个错误是不是「中断/超时」：AbortSignal.timeout 抛的 name 是 TimeoutError。 */
function isAbortError(err: unknown): boolean {
  const name = (err as { name?: unknown } | null)?.name;
  return name === 'AbortError' || name === 'TimeoutError';
}

/**
 * 把请求异常翻译成用户能懂的说明。
 *
 * 只区分「超时」与「连不上/服务端出错」两种：两者的下一步动作都是检查网络后重试，
 * 但说清是哪一种能省掉一轮「我网络没问题啊」的困惑。
 */
export function describeConnectionError(err: unknown): string {
  return isAbortError(err) ? REQUEST_TIMEOUT_MESSAGE : SERVER_UNREACHABLE_MESSAGE;
}

/**
 * 取当前登录用户。
 *
 * 未登录返回 `null`：启动时探测登录态本来就会拿到 401，这是**预期结果而非错误**，
 * 所以关掉 401 的全局通知，也不抛异常。
 */
export async function fetchCurrentUser(): Promise<AuthUser | null> {
  const response = await apiFetch('/api/auth/me', {
    notifyUnauthorized: false,
    timeoutMs: AUTH_TIMEOUT_MS,
  });

  if (response.status === 401) return null;
  if (!response.ok) throw new Error(`HTTP ${response.status}`);

  return (await response.json()) as AuthUser;
}

/**
 * 登录第一步的结果。
 *
 * - 204 空响应：未启用两步验证的账号直接拿到了会话 cookie（既有路径，`{ok: true}` 逐字不变）；
 * - 200 JSON `{mfa_required: true, mfa_token}`：密码对了但账号启用了两步验证，**没有**会话，
 *   凭半程令牌 + 验证码走 `verifyMfa` 才完成登录（见 `app/api/auth.py:login` 的定版形状）；
 * - 失败：凭据错误等既有口径。
 */
export type LoginResult =
  | { ok: true }
  | { ok: true; mfaRequired: true; mfaToken: string }
  | { ok: false; message: string };

/**
 * 登录。
 *
 * **必须用表单编码**：后端复用 `OAuth2PasswordRequestForm`，字段名是 `username`
 * （填邮箱）而不是 `email`。发 JSON 会得到 422，而不是「密码错误」这种有意义的提示。
 *
 * 成功未启用两步验证时返回 204（无响应体）——凭据是 cookie 本身，不在响应体里；
 * 已启用时返回 200 JSON 半程信号（见 `LoginResult`），此时还没有 cookie。
 */
export async function login(email: string, password: string): Promise<LoginResult> {
  const response = await apiFetch('/api/auth/login', {
    method: 'POST',
    headers: { 'Content-Type': 'application/x-www-form-urlencoded' },
    body: new URLSearchParams({ username: email, password }),
    notifyUnauthorized: false,
    timeoutMs: AUTH_TIMEOUT_MS,
  });

  if (!response.ok) {
    return { ok: false, message: describeAuthError(await readErrorDetail(response), response.status) };
  }

  // 204 是既有成功路径：响应没有 body，不要尝试解析（解析空 body 会抛错）
  if (response.status === 204) return { ok: true };

  // 其余 2xx 只有 MFA 半程信号一种形状：认得出才算第二步，认不出按既有成功处理
  // （探测 `/me` 那一步会立刻验证 cookie 是否真的建立，不会静默假成功）
  try {
    const body = (await response.json()) as { mfa_required?: unknown; mfa_token?: unknown };
    if (body?.mfa_required === true && typeof body.mfa_token === 'string' && body.mfa_token) {
      return { ok: true, mfaRequired: true, mfaToken: body.mfa_token };
    }
  } catch {
    // 非 JSON 的成功响应：落回既有成功口径，交给后面的会话探测兜底
  }
  return { ok: true };
}

/** 第二步失败兜底文案：服务端故意不区分码错与令牌失效，前端也不能替它猜是哪个。 */
export const MFA_VERIFY_FAILED_MESSAGE = '验证码不正确或登录已过期，请重试或重新登录';

/**
 * 第二步错误 → 用户可读文案。
 *
 * 服务端对一切第二步失败统一回 401 `LOGIN_BAD_CREDENTIALS`（不可区分是设计要求）：
 * 这里把它翻成同一句「码或登录过期」——不能复用全局的 `LOGIN_BAD_CREDENTIALS → 邮箱或密码错误`
 * 映射，那是第一步的口径，用在第二步会把用户引去重输密码（密码本来就已经对了）。
 */
export function describeMfaVerifyError(detail: string, status?: number): string {
  if (detail === 'LOGIN_BAD_CREDENTIALS' || status === 401) return MFA_VERIFY_FAILED_MESSAGE;
  if (detail && /[\u4e00-\u9fff]/.test(detail)) return detail;
  return describeAuthError(detail, status);
}

/**
 * 登录第二步：半程令牌 + 六位验证码换会话。
 *
 * 契约：`POST /api/auth/mfa/verify`，JSON body `{mfa_token, code}`，成功 204 并下发与正常登录
 * 同一条路径的 cookie。`notifyUnauthorized: false` 不能漏：401 在这里是「码错/令牌过期」的
 * 预期结果，用户此时还没有登录态，走全局 401 只会把人打回第一步、连重试的机会都没有。
 * 验证码先经 `sanitizeTotpCode` 净化（只留数字六位）再发出；半程令牌只存在于本次调用与
 * `useAuth` 的内存状态里，不落任何持久化。
 */
export async function verifyMfa(mfaToken: string, code: string): Promise<AuthResult> {
  let response: Response;
  try {
    response = await apiFetch('/api/auth/mfa/verify', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ mfa_token: mfaToken, code: sanitizeTotpCode(code) }),
      notifyUnauthorized: false,
      timeoutMs: AUTH_TIMEOUT_MS,
    });
  } catch (err) {
    console.error('两步验证请求失败:', err);
    return { ok: false, message: describeConnectionError(err) };
  }

  if (response.ok) return { ok: true };

  return { ok: false, message: describeMfaVerifyError(await readErrorDetail(response), response.status) };
}

/** 生成两步验证待确认 secret 的结果（明文只在这一次响应里出现，见 `setupMfa`）。 */
export interface MfaSetupData {
  secret: string;
  otpauthUri: string;
}

export type MfaSetupResult = { ok: true; data: MfaSetupData } | { ok: false; message: string };

/**
 * 生成新的两步验证 secret（待确认态）。
 *
 * 契约：`POST /api/auth/mfa/setup`（无请求体），成功 200 `{secret, otpauth_uri}`。
 * 前端只展示文本物料（本前端没有二维码库，不为扫码硬加依赖）：
 * secret 供手动录入，otpauth URI 供验证器 App 导入。两者都不得落任何持久化，
 * 用户确认启用后就应从界面状态里清掉。重复调用覆盖上一个待确认 secret（服务端语义）。
 */
export async function setupMfa(): Promise<MfaSetupResult> {
  let response: Response;
  try {
    response = await apiFetch('/api/auth/mfa/setup', {
      method: 'POST',
      timeoutMs: AUTH_TIMEOUT_MS,
    });
  } catch (err) {
    console.error('生成两步验证请求失败:', err);
    return { ok: false, message: describeConnectionError(err) };
  }

  if (!response.ok) {
    return { ok: false, message: describeAuthError(await readErrorDetail(response), response.status) };
  }

  try {
    const body = (await response.json()) as { secret?: unknown; otpauth_uri?: unknown };
    if (typeof body?.secret !== 'string' || !body.secret || typeof body?.otpauth_uri !== 'string' || !body.otpauth_uri) {
      return { ok: false, message: '服务器返回的两步验证信息不完整，请重试' };
    }
    return { ok: true, data: { secret: body.secret, otpauthUri: body.otpauth_uri } };
  } catch {
    return { ok: false, message: '服务器返回的两步验证信息无效，请重试' };
  }
}

/**
 * 验证码确认启用两步验证。契约：`POST /api/auth/mfa/confirm` `{code}` → 204。
 * 码错回 400 `MFA_BAD_CODE`，表单留在原地可重试（服务端不启用、不清待确认 secret）。
 */
export async function confirmMfa(code: string): Promise<AuthResult> {
  let response: Response;
  try {
    response = await apiFetch('/api/auth/mfa/confirm', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ code: sanitizeTotpCode(code) }),
      timeoutMs: AUTH_TIMEOUT_MS,
    });
  } catch (err) {
    console.error('确认启用两步验证失败:', err);
    return { ok: false, message: describeConnectionError(err) };
  }

  if (response.ok) return { ok: true };

  return { ok: false, message: describeAuthError(await readErrorDetail(response), response.status) };
}

/**
 * 关闭两步验证（双因子确认）。契约：`POST /api/auth/mfa/disable` `{password, code}` → 204。
 *
 * 密码错回 400 `MFA_BAD_CREDENTIALS`、验证码错回 400 `MFA_BAD_CODE`；两者用的都是 400 而非
 * 401，与改密「填错当前密码不登出」同口径（本调用也没有 `notifyUnauthorized: false` 需要：
 * 401 只会在会话真的失效时出现，那时走全局退出是正确的）。调用方提交后必须清掉密码状态。
 */
export async function disableMfa(password: string, code: string): Promise<AuthResult> {
  let response: Response;
  try {
    response = await apiFetch('/api/auth/mfa/disable', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ password, code: sanitizeTotpCode(code) }),
      timeoutMs: AUTH_TIMEOUT_MS,
    });
  } catch (err) {
    console.error('关闭两步验证失败:', err);
    return { ok: false, message: describeConnectionError(err) };
  }

  if (response.ok) return { ok: true };

  return { ok: false, message: describeAuthError(await readErrorDetail(response), response.status) };
}

export interface ChangePasswordInput {
  currentPassword: string;
  newPassword: string;
}

/**
 * 修改**当前账号**的密码。
 *
 * 成功返回 204，同时服务端会让该账号的**全部会话**立即失效（包括发起请求的这一个），
 * 所以调用方随后必须把 UI 退回登录页——继续用旧会话只会拿到 401。
 *
 * 401 不在这里处理：那是「会话已失效」的全局路径（`apiFetch` 会通知 `useAuth`）；
 * 表单填错当前密码返回的是 400，留在原地重试。
 */
export async function changePassword(input: ChangePasswordInput): Promise<AuthResult> {
  let response: Response;
  try {
    response = await apiFetch('/api/auth/change-password', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        current_password: input.currentPassword,
        new_password: input.newPassword,
      }),
      timeoutMs: AUTH_TIMEOUT_MS,
    });
  } catch (err) {
    console.error('修改密码请求失败:', err);
    return { ok: false, message: describeConnectionError(err) };
  }

  if (response.ok) return { ok: true };

  return { ok: false, message: describeAuthError(await readErrorDetail(response), response.status) };
}

export interface ResetPasswordInput {
  token: string;
  password: string;
}

/**
 * 凭管理员签发的令牌重置密码。
 *
 * 契约：`POST /api/auth/reset-password`，JSON body `{token, password}`，成功 204。
 * 本部署没有邮件通道：令牌由管理员线下转交（`<站点>/reset-password?token=...`），
 * 本函数只把页面内存里的令牌放进这一次请求——不落任何持久化，调用后页面应立即清掉输入状态。
 *
 * 服务端对令牌无效/过期/已消费统一回 400 `RESET_PASSWORD_BAD_TOKEN`（不区分原因，
 * 防枚举），前端就显示一句「链接无效或已过期」；强度不合规回带原因的 400，原因原样透出
 * （与注册/改密的密码错误同口径）。`notifyUnauthorized: false`：这页本来就没有登录态，
 * 401 只会是预期外的响应，走全局「会话失效」通知没有意义。
 */
export async function resetPassword(input: ResetPasswordInput): Promise<AuthResult> {
  let response: Response;
  try {
    response = await apiFetch('/api/auth/reset-password', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ token: input.token, password: input.password }),
      notifyUnauthorized: false,
      timeoutMs: AUTH_TIMEOUT_MS,
    });
  } catch (err) {
    console.error('重置密码请求失败:', err);
    return { ok: false, message: describeConnectionError(err) };
  }

  if (response.ok) return { ok: true };

  return { ok: false, message: describeAuthError(await readErrorDetail(response), response.status) };
}

/** step-up 密码不正确时的兜底文案（拿不到服务端可读 detail 时用）。 */
export const STEP_UP_BAD_PASSWORD_MESSAGE = '密码不正确';

/** step-up 服务暂不可用（503）且拿不到服务端可读 detail 时的兜底文案。 */
export const STEP_UP_UNAVAILABLE_MESSAGE = '验证服务暂时不可用，请稍后重试';

const STEP_UP_ERROR_MESSAGES: Record<string, string> = {
  STEP_UP_BAD_CREDENTIALS: STEP_UP_BAD_PASSWORD_MESSAGE,
  STEP_UP_BAD_PASSWORD: STEP_UP_BAD_PASSWORD_MESSAGE,
  STEP_UP_UNAVAILABLE: STEP_UP_UNAVAILABLE_MESSAGE,
};

/**
 * step-up 错误 → 用户可读文案。
 *
 * 优先级：已知错误码映射 > 服务端中文 detail 原样透出（可读文案优先用服务端的）>
 * 按状态码兜底（401 → 「密码不正确」、503 → 服务暂不可用）> 既有认证错误口径
 * （如 422 的字段校验映射）。401 兜底成「密码不正确」是因为密码错是这条接口的
 * 预期失败：读不到 detail 也不该把一句 `请求失败（HTTP 401）` 丢给用户。
 */
export function describeStepUpError(detail: string, status?: number): string {
  const known = STEP_UP_ERROR_MESSAGES[detail];
  if (known) return known;
  if (detail && /[\u4e00-\u9fff]/.test(detail)) return detail;
  if (status === 401) return STEP_UP_BAD_PASSWORD_MESSAGE;
  if (status === 503) return STEP_UP_UNAVAILABLE_MESSAGE;
  return describeAuthError(detail, status);
}

/**
 * 重新验证当前账号密码（step-up），为开启 execute / manage / dangerous 换取服务端 grant。
 *
 * 契约：`POST /api/auth/step-up`，JSON body `{"password": "..."}`，成功 204（无响应体，
 * 不要按 200 解析 body）；密码错 401；服务暂不可用 503。成功后 grant 有效期 5 分钟，
 * 其间对话请求携带高权限键才会被服务端保留。
 *
 * `notifyUnauthorized: false` 不能漏：401 在这里是「密码错」的预期结果，不是会话失效，
 * 若走全局 401 通知，输错一次密码就会被登出（与改密码表单「400 留在原地重试」同理，
 * 只是这里的错误码是 401）。密码只出现在本次请求的 body 里：不落任何持久化，
 * 调用方提交后应立即清空输入状态，日志也只记异常本身、不记密码。
 */
export async function verifyStepUp(password: string): Promise<AuthResult> {
  let response: Response;
  try {
    response = await apiFetch('/api/auth/step-up', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ password }),
      notifyUnauthorized: false,
      timeoutMs: AUTH_TIMEOUT_MS,
    });
  } catch (err) {
    console.error('step-up 验证请求失败:', err);
    return { ok: false, message: describeConnectionError(err) };
  }

  // 204 是成功：响应体为空，只看状态不解析 body（response.ok 覆盖 204）
  if (response.ok) return { ok: true };

  return { ok: false, message: describeStepUpError(await readErrorDetail(response), response.status) };
}

/** 注册。成功返回 201，但**不会自动登录**——调用方需要再走一次 `login`。
 *
 * 注册完全开放，只需邮箱 + 密码；建出来的账号是普通用户（`role=user`）。
 * 权限只能由超管在管理后台授予，不存在自助提权的路径。
 */
export async function register(email: string, password: string): Promise<AuthResult> {
  const response = await apiFetch('/api/auth/register', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ email, password }),
    notifyUnauthorized: false,
    timeoutMs: AUTH_TIMEOUT_MS,
  });

  if (response.ok) return { ok: true };

  return { ok: false, message: describeAuthError(await readErrorDetail(response), response.status) };
}

/**
 * 登出。服务端会删掉会话记录，因此这是**真实失效**，不只是清本地 cookie。
 *
 * 失败重试一次：凭据是 HttpOnly cookie，用户没法手动清，服务端会话没删掉就意味着
 * 刷新页面又「自动登录」回来。一次重试能挡掉网络抖动与瞬时 5xx；两次都失败则抛错，
 * 由调用方决定怎么提示（见 `logoutAndClearLocalData`）。
 */
export async function logout(): Promise<void> {
  try {
    await requestLogout();
  } catch (err) {
    // 401 说明服务端会话已经不存在：这正是登出想要的结果，没必要再试或报警。
    if (isUnauthorizedError(err)) return;
    console.warn('登出请求失败，重试一次:', err);
    try {
      await requestLogout();
    } catch (retryErr) {
      if (isUnauthorizedError(retryErr)) return;
      throw retryErr;
    }
  }
}

function isUnauthorizedError(err: unknown): boolean {
  return typeof err === 'object' && err !== null && (err as { status?: unknown }).status === 401;
}

async function requestLogout(): Promise<void> {
  const response = await apiFetch('/api/auth/logout', {
    method: 'POST',
    notifyUnauthorized: false,
    timeoutMs: AUTH_TIMEOUT_MS,
  });

  // 非 2xx 也算失败：服务端 500（会话没删）被当成登出成功，用户会以为已经退出
  if (!response.ok) {
    throw Object.assign(new Error(`HTTP ${response.status}`), { status: response.status });
  }
}

// ---------------------------------------------------------------------
// 动作编排
// ---------------------------------------------------------------------
export type LoginAttempt =
  | { ok: true; user: AuthUser }
  /**
   * `stage` 区分失败发生在哪一步：
   *   - `credentials`：登录请求本身失败，用户还没建立起任何会话；
   *   - `session`：POST 成功但会话没建立（cookie 没被接受、探测网络失败），
   *     调用方必须把状态明确退回未登录，不能停在「已登录但不知道是谁」。
   */
  | { ok: false; stage: 'credentials' | 'session'; message: string }
  /**
   * 密码已通过、账号启用了两步验证：还没登录，调用方留在登录页切换到验证码步骤，
   * 凭 `mfaToken` 调 `verifyMfaWithSession` 完成第二步（本变体没有 `message`：不是错误）。
   */
  | { ok: false; stage: 'mfa'; mfaToken: string };

/**
 * 登录的完整流程：POST 之后还要探测一次 `/me`。
 *
 * 登录接口只回 204（凭据是 cookie 本身），不探测就不知道「登录到底有没有生效」。
 * 两步必须包在同一个 pending 窗口里（见 `use-auth.ts` 的 `login`）。
 */
export async function loginWithSession(email: string, password: string): Promise<LoginAttempt> {
  let result: LoginResult;
  try {
    result = await login(email, password);
  } catch (err) {
    console.error('登录请求失败:', err);
    return { ok: false, stage: 'credentials', message: describeConnectionError(err) };
  }

  if (!result.ok) return { ok: false, stage: 'credentials', message: result.message };

  // 已启用两步验证：密码对了但会话还没建立，停在半程，调用方切到验证码步骤
  if ('mfaRequired' in result && result.mfaRequired) {
    return { ok: false, stage: 'mfa', mfaToken: result.mfaToken };
  }

  return fetchEstablishedUser();
}

/**
 * POST 已成功的登录（第一步直登、或第二步 verify）之后共用的后半程：探测 `/me` 确认会话真的建立。
 *
 * 两条登录路（无 MFA 的一步登录、MFA 的两步登录）必须共用这一段：cookie 有没有被浏览器接受，
 * 只有探测知道；各写一份探测就会漂移（例如只改一处漏 bump 世代，老 401 就能打掉新会话）。
 */
async function fetchEstablishedUser(): Promise<LoginAttempt> {
  try {
    const user = await fetchCurrentUser();
    if (!user) {
      // 登录接口说成功、但探测说未登录：cookie 没被浏览器接受（例如
      // AUTH_COOKIE_SECURE=true 却在 http 下访问）。宁可让用户重试，
      // 也不要进到「已登录但不知道是谁」的半残状态。
      return { ok: false, stage: 'session', message: '登录未生效，请检查浏览器是否接受 cookie' };
    }

    // 会话真正建立：从此之后，登录前发出的请求拿到的 401 都不再代表当前登录态
    bumpAuthEpoch();
    return { ok: true, user };
  } catch (err) {
    console.error('登录成功但获取用户信息失败:', err);
    return { ok: false, stage: 'session', message: describeConnectionError(err) };
  }
}

/**
 * 第二步的完整流程：POST verify（下发同一条 cookie 路径的会话）之后与直登共用探测后半程。
 *
 * 码错/令牌过期是 `credentials` 阶段失败（POST 本身被拒，`message` 已是统一口径文案）；
 * 调用方（`useAuth.verifyMfa`）据此留在验证码页原地重试，不退回密码步骤——
 * 密码已经验过，让用户重输密码没有意义；要返回第一步由页面上的「重新登录」显式触发。
 */
export async function verifyMfaWithSession(mfaToken: string, code: string): Promise<LoginAttempt> {
  const result = await verifyMfa(mfaToken, code);
  if (!result.ok) return { ok: false, stage: 'credentials', message: result.message };

  return fetchEstablishedUser();
}

export type RegisterOutcome = 'ok' | 'login-failed' | 'failed';

/**
 * 注册结果 → 表单接下来停在哪个模式（`LoginPage` 用）。
 *
 * 只有 `login-failed` 要换模式：账号已建好，留在注册模式再点一次只会拿到「该邮箱已
 * 注册」。抽成纯函数是为了能在 node 环境测住这个分支。
 */
export function modeAfterRegister(outcome: RegisterOutcome): 'login' | 'register' {
  return outcome === 'login-failed' ? 'login' : 'register';
}

export type RegisterAttempt =
  | { ok: true; outcome: 'ok'; user: AuthUser }
  | { ok: false; outcome: 'failed' | 'login-failed'; message: string };

/**
 * 注册并自动登录。
 *
 * 「注册成功但自动登录失败」必须与「注册失败」区分开：前者账号已经存在，要把用户
 * 带回登录模式直接登录（模式切换见 `modeAfterRegister`）。
 */
export async function registerWithSession(
  email: string,
  password: string
): Promise<RegisterAttempt> {
  let result: AuthResult;
  try {
    result = await register(email, password);
  } catch (err) {
    console.error('注册请求失败:', err);
    return { ok: false, outcome: 'failed', message: describeConnectionError(err) };
  }

  if (!result.ok) return { ok: false, outcome: 'failed', message: result.message };

  // 后端注册接口不下发 cookie，紧接着登一次，省掉用户再手填一遍密码
  const attempt = await loginWithSession(email, password);
  if (attempt.ok) return { ok: true, outcome: 'ok', user: attempt.user };

  // 新注册账号不可能已启用 MFA（默认关），mfa 阶段在此只是类型上兜底分支
  console.warn('账号已创建，但自动登录失败:', attempt.stage === 'mfa' ? '需要两步验证' : attempt.message);
  return { ok: false, outcome: 'login-failed', message: REGISTER_LOGIN_FAILED_MESSAGE };
}

export interface LogoutResult {
  /** 服务端是否确认会话已失效。 */
  serverConfirmed: boolean;
  /** 未确认时给用户看的说明；已确认时为 `null`。 */
  error: string | null;
}

/**
 * 登出编排：在途生成 + 服务端会话 + 本地数据，顺序是掐生成 → 失效会话 → 清本地库。
 *
 * 三步互不阻塞：任一步失败都只记日志，绝不把用户卡在「登出不了」的状态。服务端没确认
 * 时要把这件事**明确告知**——cookie 还在，刷新就会恢复登录，共享设备上用户必须知道
 * 要关掉浏览器。本地数据无论如何都清：留着就是跨账号泄漏。
 */
export async function logoutAndClearLocalData(): Promise<LogoutResult> {
  try {
    abortAllRuns();
  } catch (err) {
    console.error('中止在途生成失败:', err);
  }

  // 顺序不能换：**先推再登出**。后端登出 = 删掉 access_token 行，之后任何 push 都是
  // 401；反过来写就等于「登出前的最后一次同步」永远失败，还要多触发一次全局 401。
  // 推不上去也照常登出（不能把用户卡住），但要在日志里留下痕迹。
  try {
    const remaining = await flushPending(2_000);
    if (remaining > 0) {
      console.warn(`登出时仍有 ${remaining} 条内容未同步到服务器`);
    }
  } catch (err) {
    console.warn('登出前的最后一次同步失败:', err);
  }

  let serverConfirmed = false;
  try {
    await logout();
    serverConfirmed = true;
  } catch (err) {
    console.error('登出请求两次都失败，服务端会话可能仍然有效:', err);
  }
  stopSync();

  try {
    await clearAllLocalData();
  } catch (err) {
    console.error('清理本地会话数据失败:', err);
  }

  // 草稿在 localStorage，不在 IndexedDB 里：必须单独清，否则登出后仍能读到
  // 上一个人没发送的文本（L-06）。
  clearComposerDrafts();

  return {
    serverConfirmed,
    error: serverConfirmed ? null : LOGOUT_UNCONFIRMED_MESSAGE,
  };
}

/**
 * 把一次异步动作包进「占用中」窗口：动作开始前置 `true`，**整个动作**结束后才置 `false`。
 *
 * 抽到 lib 层的唯一目的是可测：hook 的渲染测试在本仓库没有环境（vitest 是 node，
 * 没有 jsdom），时序不变量只能在这里锁住。
 */
export async function withPending<T>(
  setPending: (pending: boolean) => void,
  action: () => Promise<T>
): Promise<T> {
  setPending(true);
  try {
    return await action();
  } finally {
    setPending(false);
  }
}

/**
 * 后端错误码 → 用户可读文案。
 *
 * 后端返回的是**错误码**（如 `LOGIN_BAD_CREDENTIALS`），直接显示毫无意义。
 */
const AUTH_ERROR_MESSAGES: Record<string, string> = {
  LOGIN_BAD_CREDENTIALS: '邮箱或密码错误',
  REGISTER_USER_ALREADY_EXISTS: '该邮箱已注册',
  REGISTER_INVALID_PASSWORD: `密码不符合要求（至少 ${MIN_PASSWORD_LENGTH} 个字符）`,
  CHANGE_PASSWORD_BAD_CREDENTIALS: '当前密码不正确',
  CHANGE_PASSWORD_SAME: '新密码不能与当前密码相同',
  // 服务端对无效/过期/已消费/账号封禁统一用这一个码：不区分原因正是防枚举的口径，
  // 前端只给一句可行动的话（找管理员重新签发），不替服务端猜是哪个原因。
  RESET_PASSWORD_BAD_TOKEN: '重置链接无效或已过期，请向管理员索取新的重置链接',
  // 两步验证管理端点的机器码（设置页启用/关闭表单用；第二步的 LOGIN_BAD_CREDENTIALS
  // 不走这张表，口径不同见 describeMfaVerifyError）
  MFA_BAD_CODE: '验证码不正确',
  MFA_BAD_CREDENTIALS: '当前密码不正确',
  MFA_NOT_SETUP: '请先生成两步验证设置，再输入验证码确认',
  MFA_NOT_ENABLED: '两步验证尚未启用',
  MFA_ALREADY_ENABLED: '两步验证已启用，请先关闭再重新设置',
};

/** 字段路径里常见的字段名 → 中文。取不到就保留英文路径，至少能定位。 */
const FIELD_LABELS: Record<string, string> = {
  email: '邮箱',
  username: '邮箱',
  password: '密码',
  new_password: '新密码',
};

/**
 * 常见 422 校验原文 → 中文说明（`$1` 用正则第一个捕获组填充）。
 *
 * 匹配的是**片段**而不是整句：pydantic 的 `msg` 会带上下文，例如
 * `value is not a valid email address: An email address must have an @-sign.`，
 * 精确等值匹配基本命中不了。
 */
const VALIDATION_MESSAGES: Array<[RegExp, string]> = [
  [/not a valid email|must have an @-sign/i, '格式不正确'],
  [/field required/i, '为必填项'],
  [/at least (\d+) character/i, '至少需要 $1 个字符'],
  [/at most (\d+) character/i, '最多 $1 个字符'],
];

/** 拆 `readErrorDetail` 数组分支拼出的 `字段路径: 原文`。字段路径本身不含冒号。 */
function splitFieldPath(detail: string): { field: string; message: string } {
  const index = detail.indexOf(': ');
  if (index === -1) return { field: '', message: detail };
  return { field: detail.slice(0, index), message: detail.slice(index + 2) };
}

function mapValidationMessage(message: string): string | null {
  for (const [pattern, template] of VALIDATION_MESSAGES) {
    const match = pattern.exec(message);
    if (match) return template.replace('$1', match[1] ?? '');
  }
  return null;
}

export function describeAuthError(detail: string, status?: number): string {
  if (!detail) return status ? `请求失败（HTTP ${status}）` : '请求失败，请稍后重试';

  const known = AUTH_ERROR_MESSAGES[detail];
  if (known) return known;

  // 改密的密码策略错误带了前缀（`CHANGE_PASSWORD_INVALID: <reason>`）：
  // 把 reason 原样交给用户，别把机器码一起显示
  const invalidNewPassword = /^CHANGE_PASSWORD_INVALID:\s*(.+)$/.exec(detail);
  if (invalidNewPassword) return invalidNewPassword[1];

  // 重置密码的强度错误同形状（`RESET_PASSWORD_INVALID_PASSWORD: <reason>`，与注册一致）：
  // reason 是后端给的中文说明（如「密码至少需要 12 个字符」），原样透出、只换掉机器码。
  const invalidResetPassword = /^RESET_PASSWORD_INVALID_PASSWORD:\s*(.+)$/.exec(detail);
  if (invalidResetPassword) return invalidResetPassword[1];

  const { field, message } = splitFieldPath(detail);
  const mapped = mapValidationMessage(message);
  if (mapped) {
    const label = FIELD_LABELS[field];
    if (label) return `${label}${mapped}`;
    return field ? `${field}: ${mapped}` : mapped;
  }

  // 后端 reason 这类本来就是中文说明（如密码太短）：直接用，不要套前缀
  if (/[\u4e00-\u9fff]/.test(detail)) return detail;

  // 兜底：保留原文（可诊断），但补一句中文说明，免得用户只看到一句英文
  return `认证请求失败：${detail}`;
}