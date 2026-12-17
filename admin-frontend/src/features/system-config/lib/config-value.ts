/**
 * 配置项取值的纯函数：草稿 ↔ 提交值、前端校验、范围提示、风险与来源文案。
 *
 * 单独成文件（而不是写在组件里）有两个原因：一是这些转换是「管理员输入什么就该落库
 * 什么」的唯一裁判，写错了不会报错，只会把配置改成一个能启动但行为不对的值，需要能在
 * node 环境的 vitest 里直接断言；二是组件文件只导出组件，Fast Refresh 才不用整页重挂。
 */
import { type AdminSystemConfigItem } from '@/lib/admin'

/** 输入框里的草稿一律是字符串，提交前才按 `kind` 解析。 */
export function configDraftFromItem(item: AdminSystemConfigItem): string {
  // 机密项的 `value` 恒为 null（后端只回掩码）：留空表示「还没输入新值」
  if (item.kind === 'secret') return ''
  if (item.value === null) return ''
  return String(item.value)
}

export type ConfigParseResult =
  { ok: true; value: string | number } | { ok: false; message: string }

/** 是否数值型：只有这两种要过区间校验。 */
function isNumericKind(kind: AdminSystemConfigItem['kind']): boolean {
  return kind === 'int' || kind === 'float'
}

/**
 * 把草稿解析成提交值；不合法时返回给用户看的一句话。
 *
 * 数字用正则而不是 `Number()` 直接判：`Number('')` 是 0、`Number(' 12 ')` 是 12、
 * `Number('0x10')` 是 16，光看 `Number.isFinite` 会让一堆半截输入悄悄落库。校验放在
 * 显式「保存」之后（见 `ConfigItemCard`），所以这里宁可严格。
 */
export function parseConfigDraft(
  item: AdminSystemConfigItem,
  draft: string
): ConfigParseResult {
  const trimmed = draft.trim()

  switch (item.kind) {
    case 'int': {
      if (!/^-?\d+$/.test(trimmed)) return { ok: false, message: '必须是整数' }
      const parsed = Number(trimmed)
      if (!Number.isSafeInteger(parsed))
        return { ok: false, message: '超出可表示的整数范围' }
      return checkBounds(item, parsed)
    }

    case 'float': {
      // 刻意不接受 `1e5` / `.5` / `5.`：这三种写法在输入框里更常是手滑，而不是本意
      if (!/^-?\d+(\.\d+)?$/.test(trimmed))
        return { ok: false, message: '必须是数字（可带小数）' }
      const parsed = Number(trimmed)
      if (!Number.isFinite(parsed))
        return { ok: false, message: '超出可表示的范围' }
      return checkBounds(item, parsed)
    }

    case 'enum': {
      const choices = item.choices ?? []
      // 后端没给选项时无从校验，交给后端拒绝（详情会显示在 toast 里）
      if (choices.length === 0) return { ok: true, value: trimmed }
      if (!choices.includes(trimmed))
        return { ok: false, message: `必须是 ${choices.join(' / ')} 之一` }
      return { ok: true, value: trimmed }
    }

    case 'secret': {
      // 空串不等于「清空」：后端把空串当一次写入，密钥会变成空值而 `is_overridden` 变真，
      // 界面上看起来「配置过了」但实际不可用。要回到默认值只能走「恢复默认」。
      if (!trimmed) return { ok: false, message: '密钥不能为空' }
      return { ok: true, value: trimmed }
    }

    case 'csv':
    case 'str':
    case 'bool':
    default:
      // bool 走 Switch，不经过草稿；str / csv 允许空串（很多项的空串就是「不启用」）
      return { ok: true, value: trimmed }
  }
}

/**
 * 区间校验：`minimum` / `maximum` 由后端按字段的约束给出，可能只有一侧。
 *
 * `minimum_exclusive` / `maximum_exclusive` 区分 `gt=0` 与 `ge=0`：只比数值会让
 * 前者（例如 `CONTEXT_SAFETY_RATIO`）在本地放行 0，提交后才被后端 422 拒绝。
 */
function checkBounds(
  item: AdminSystemConfigItem,
  parsed: number
): ConfigParseResult {
  const {
    minimum,
    maximum,
    minimum_exclusive: minExclusive,
    maximum_exclusive: maxExclusive,
  } = item
  if (minimum !== null && (minExclusive ? parsed <= minimum : parsed < minimum))
    return {
      ok: false,
      message: minExclusive ? `必须大于 ${minimum}` : `不能小于 ${minimum}`,
    }
  if (maximum !== null && (maxExclusive ? parsed >= maximum : parsed > maximum))
    return {
      ok: false,
      message: maxExclusive ? `必须小于 ${maximum}` : `不能大于 ${maximum}`,
    }
  return { ok: true, value: parsed }
}

/** 数值框下面的常驻提示：没有上下限时也要说清是整数还是小数。 */
export function describeConfigRange(
  item: AdminSystemConfigItem
): string | null {
  if (!isNumericKind(item.kind)) return null

  const unit = item.kind === 'int' ? '整数' : '小数'
  const {
    minimum,
    maximum,
    minimum_exclusive: minExclusive,
    maximum_exclusive: maxExclusive,
  } = item

  if (
    minimum !== null &&
    maximum !== null &&
    !minExclusive &&
    !maxExclusive
  ) {
    return `${unit}，${minimum} – ${maximum}`
  }
  const lower =
    minimum === null
      ? null
      : `${minExclusive ? '大于' : '不小于'} ${minimum}`
  const upper =
    maximum === null
      ? null
      : `${maxExclusive ? '小于' : '不大于'} ${maximum}`
  if (lower && upper) return `${unit}，${lower}且${upper}`
  if (lower) return `${unit}，${lower}`
  if (upper) return `${unit}，${upper}`
  return unit
}

/**
 * 输入框的 placeholder。
 *
 * 只在输入框空着时可见，所以放的是「长什么样」的最小例子；为什么会这样写在
 * `describeConfigHint` 里（那句要常驻，输入之后也看得见）。
 */
export function describeConfigPlaceholder(item: AdminSystemConfigItem): string {
  switch (item.kind) {
    case 'csv':
      return 'a,b'
    case 'str':
      return '留空表示空字符串'
    case 'enum':
      return '选择取值'
    default:
      return ''
  }
}

/**
 * 控件下方的常驻提示。
 *
 * 与 placeholder 分开：placeholder 一输入就消失，而这几句（尤其分隔符）是**填的时候**
 * 要盯着看的。只给真正需要常驻说明的类型返回文案——枚举有一个下拉本身，再垫一句
 * 「选择取值」只是噪音。
 */
export function describeConfigHint(item: AdminSystemConfigItem): string | null {
  return item.kind === 'csv' ? '用英文逗号分隔；留空表示不配置' : null
}

/**
 * `risk: caution` 项的二次确认文案。
 *
 * 按 key 一句一句写，而不是套一句「此操作有风险」：确认框唯一的作用是让人在点下去之前
 * 想到后果，「有风险」不提供任何可判断的信息。没收录的 key（后端新增的项、或这版前端还
 * 没跟上的部署）退回该 item 自己的 `help`——那也是后端为这一个字段写的说明，仍然是
 * 「按项」的文案，不会退化成统一套话。
 */
const RISK_NOTES: Record<string, string> = {
  CONTEXT_GUARD_MODE:
    '关掉超限判定后，超出模型窗口的历史会原样发给上游：失败发生在网关侧，用户收到的是一句上游报错，而不是「请整理或新开会话」。',
  CONTEXT_SAFETY_RATIO:
    '安全系数贴着 1 时，估算误差就会把请求顶到窗口边缘，表现为偶发的上游超限错误；留一成余量是为了吸收估算偏差。',
  SANDBOX_ENABLED:
    '打开沙箱等于给用户一台能跑任意命令的机器：先确认并发上限、空闲回收与出站策略都符合节点容量。',
  SANDBOX_EGRESS:
    '放开出站后，沙箱里的代码能直接访问内网和任意外部地址：这是数据外带与横向移动的现成通道。',
  SANDBOX_MAX_CONCURRENT:
    '并发上限是节点容量的保护线：调到容量之上，建机会开始超时失败，而不是排队等待。',
  RATE_LIMIT_ON_REDIS_ERROR:
    '故障时放行，等于让限流只在 Redis 正常时存在：抖动的那几分钟里，任何人都不受配额约束。',
  CHAT_RATE_LIMIT_PER_MINUTE:
    '设成 0 就是不限流：单个账号能在几分钟内把上游额度（和这张账单）打光。',
  AUTH_RATE_LIMIT_PER_MINUTE:
    '登录限流调到 0 或极大：撞库脚本可以无节制地猜密码，唯一成本只剩网络往返。',
  ACCOUNT_LOGIN_FAILURE_LIMIT_PER_HOUR:
    '关掉按账号的失败上限后，分布式凭据填充换个出口就能一直试；这是唯一按账号生效的那道限制。',
  REGISTRATION_ENABLED:
    '打开后任何拿到地址的人都能自助注册；没有邀请或审批兜底时，等于把服务开放给公网。',
  AUTH_COOKIE_SECURE:
    '关掉 Secure 后会话 cookie 会随明文 HTTP 一起发出，同一条链路上的抓包就能拿到登录态。',
  AUTH_COOKIE_SAMESITE:
    '放宽后别的站点发起的请求也会带上会话 cookie，跨站伪造的防线只剩 CSRF 校验这一道。',
  SESSION_LIFETIME_SECONDS:
    '登录态有效期同时决定 cookie 的 Max-Age：调大等于让被窃取的 cookie 在同样长的时间里一直可用。',
  AUTH_SECRET:
    '换掉签名密钥会让已加密的提供商 API Key 全部解不开（需要在后台重填），同时所有重置密码令牌失效。',
  PROVIDER_KEY_SECRET_PREVIOUS:
    '轮换完成后还留着旧密钥，等于泄露的那把旧钥匙一直能解开库里的密文。',
  DATABASE_STATEMENT_TIMEOUT_MS:
    '设成 0 就不限制语句时长：一条慢查询会一直占着连接，连接池满之后整个后台开始超时。',
  DATABASE_POOL_SIZE:
    '池大小要按 worker 数相乘：调到数据库实例的上限之上，拖垮的是数据库，不会变快。',
  REDIS_MAX_CONNECTIONS:
    '连接数按进程数相乘：超过 Redis 的 maxclients 之后，新连接会被直接拒绝。',
  TRUSTED_PROXY_HEADERS:
    '标头只在直连对端落在受信 IP 内时才采信；受信范围放得太宽，任何客户端都能自带 X-Forwarded-For 伪造来源 IP，按 IP 的限流与审计会一起失真。',
  TRUSTED_PROXY_IPS:
    '受信代理范围写宽了（例如整段内网），任何能直连的客户端都能自称代理并伪造来源 IP，按 IP 的限流与审计会一起失真。',
}

/**
 * 拼出一次 caution 确认的完整文案。
 *
 * `nextLabel` 是即将写入的值的展示形态（布尔翻成「开启 / 关闭」），让管理员在确认框里
 * 也能看到自己到底要改到哪一档，而不只是「确定要改吗」。
 */
export function configRiskNote(
  item: AdminSystemConfigItem,
  nextLabel: string
): string {
  const note = RISK_NOTES[item.key]
  const head = `把「${item.label}」改成 ${nextLabel}。`
  if (note) return `${head}${note}`
  const help = item.help.trim()
  return help
    ? `${head}${help}`
    : `${head}这一项影响运行中的服务，确认无误再保存。`
}

/**
 * 时间戳的用户文案（本地时区，精确到分钟）。
 *
 * 解析不出来就返回 null（宁可只显示「已自定义」，也不要在 tooltip 里摆一个
 * `Invalid Date`）；精确到分钟是因为这一列只用来回答「什么时候被谁动过」。
 */
export function formatConfigTimestamp(iso: string | null): string | null {
  if (!iso) return null
  const date = new Date(iso)
  if (Number.isNaN(date.getTime())) return null

  const pad = (value: number) => String(value).padStart(2, '0')
  return `${date.getFullYear()}-${pad(date.getMonth() + 1)}-${pad(date.getDate())} ${pad(
    date.getHours()
  )}:${pad(date.getMinutes())}`
}

/**
 * 状态标记的 tooltip 文案：默认值显示默认取值，已自定义显示最近一次改动的痕迹。
 *
 * 「被谁改过」在多人共用一个后台时是判断「这个值可信吗」的唯一线索，所以它跟着状态
 * 标记一起出现，而不是藏在单独的一页审计里。
 */
export function describeConfigSource(item: AdminSystemConfigItem): string {
  if (!item.is_overridden) {
    return `当前用的是默认值 ${item.default_text || '（空）'}，后台没有覆盖记录。`
  }

  const at = formatConfigTimestamp(item.updated_at)
  const by = item.updated_by
  if (at && by) return `已在后台自定义，最近一次 ${at} 由 ${by} 修改。`
  if (at) return `已在后台自定义，最近一次修改于 ${at}。`
  if (by) return `已在后台自定义，由 ${by} 修改。`
  return '已在后台自定义。'
}
