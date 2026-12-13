/**
 * 登录后回跳目标的白名单校验：只接受**同源**的绝对路径。
 *
 * 只判 `startsWith('/')` 是不够的：`//evil.com` 是协议相对 URL，浏览器会把它当成
 * `https://evil.com`；`/\evil.com` 在多数浏览器里同样被规整成 `//evil.com`。
 * 登录页的 `redirect` 查询参数可以被外部链接构造，把不可信字符串直接交给
 * `navigate()` 就是一次开放重定向：刚输完密码的管理员会被送到攻击者的钓鱼页，
 * 而地址栏在跳转前一刻还是本站域名。
 *
 * 控制字符一并拒绝：URL 解析器会把 TAB/LF/CR 从地址里剔掉，`/\t/evil.com` 同样
 * 会变成 `//evil.com`。
 */
export const REDIRECT_FALLBACK_PATH = '/overview'

export function safeRedirectPath(from: unknown): string {
  if (typeof from !== 'string') return REDIRECT_FALLBACK_PATH
  if (!from.startsWith('/')) return REDIRECT_FALLBACK_PATH
  // `//host` 与 `/\host`（浏览器把反斜杠当路径分隔符）都会跳出本站
  if (from.startsWith('//') || from.startsWith('/\\')) return REDIRECT_FALLBACK_PATH
  // 控制字符（含 TAB/LF/CR）会被 URL 解析器剔掉，`/\t/evil.com` 同样变成 `//evil.com`。
  for (const char of from) {
    const code = char.codePointAt(0) ?? 0
    if (code < 0x20 || code === 0x7f) return REDIRECT_FALLBACK_PATH
  }
  return from
}
