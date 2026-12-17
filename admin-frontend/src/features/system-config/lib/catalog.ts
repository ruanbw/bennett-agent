/**
 * 系统配置目录的纯函数：找分组、原地替换一项。
 *
 * 分组与配置项都由后端 `GET /api/admin/system-config` 决定，前端不写死任何一份清单——
 * 但「裸路径落到哪一组」必须有个确定答案，所以默认分组在这里声明（见
 * `routes/_authenticated/system-config/index.tsx`）。
 */
import {
  type AdminSystemConfigCatalog,
  type AdminSystemConfigGroup,
  type AdminSystemConfigItem,
} from '@/lib/admin'

/**
 * 裸路径 `/system-config` 落到哪个分组。
 *
 * 选 `model` 而不是按字母序第一组：模型运行时是管理员最常改的一组（上下文策略、压缩
 * 参数），也是「后台里能不能用」最直接的开关。
 */
export const DEFAULT_SYSTEM_CONFIG_GROUP = 'model'

/**
 * 这一组是否可以由当前角色编辑。
 *
 * 后端对安全组（`PERMISSION_CEILING`、登录限流等）要求 superadmin，前端提前禁用，
 * 避免「填完点保存才 403」。其余分组 admin 即可。
 */
export function canEditSystemConfigGroup(
  groupKey: string,
  role: string | null | undefined
): boolean {
  return groupKey !== 'security' || role === 'superadmin'
}

/**
 * 单个配置项是否可以由当前角色编辑。
 *
 * 后端按 `requires_superadmin` 给出 `superadmin_only`：除了整个 security 组，还有两项
 * 注册在 limits 组、但 `=0` 就等于关掉登录防护的认证限流（`AUTH_RATE_LIMIT_PER_MINUTE`、
 * `ACCOUNT_LOGIN_FAILURE_LIMIT_PER_HOUR`）。只看分组会让普通 admin 在 limits 组看到它们可编辑，
 * 填完点保存才收到 403。
 */
export function canEditSystemConfigItem(
  item: Pick<AdminSystemConfigItem, 'superadmin_only'>,
  role: string | null | undefined
): boolean {
  return !item.superadmin_only || role === 'superadmin'
}

/** 按 key 找分组；地址里的分组名不存在时返回 undefined。 */
export function findSystemConfigGroup(
  catalog: AdminSystemConfigCatalog,
  key: string
): AdminSystemConfigGroup | undefined {
  return catalog.groups.find((group) => group.key === key)
}

/**
 * 把 `PUT` 返回的 item 原地替换进目录缓存。
 *
 * 保存成功后**不**整页重取：目录接口一次返回六组，为了一个字段重取等于把其余五组一起
 * 判失效，还会让页面闪一次 loading。返回的 item 就是服务端真值（带新的 `updated_at` /
 * `updated_by`），替换掉那一项即可。
 *
 * 目录里找不到这个 key（后端刚加了项、而前端缓存还是旧的）时原样返回：不凭空插入一个
 * 位置，下次重取会把它带出来。
 */
export function replaceSystemConfigItem(
  catalog: AdminSystemConfigCatalog,
  item: AdminSystemConfigItem
): AdminSystemConfigCatalog {
  let changed = false

  const groups = catalog.groups.map((group) => {
    if (!group.items.some((existing) => existing.key === item.key)) return group
    changed = true
    return {
      ...group,
      items: group.items.map((existing) =>
        existing.key === item.key ? item : existing
      ),
    }
  })

  return changed ? { ...catalog, groups } : catalog
}
