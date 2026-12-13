/**
 * 用户行上的「能不能操作」规则。
 *
 * 全部是纯函数：界面只负责把返回的原因显示出来。真正的裁决在后端（等级校验、
 * 会话清理），前端提前禁用只是省掉一轮「点了才报错」的往返。
 */
import { type AdminUser, type SettableRole } from '@/lib/admin'

/** 当前登录账号：按邮箱比较，大小写不敏感（登录接口不区分大小写）。 */
export function isSelf(
  user: AdminUser,
  currentUserEmail: string | null
): boolean {
  if (!currentUserEmail) return false
  return user.email.toLowerCase() === currentUserEmail.toLowerCase()
}

/**
 * 这一行为什么不能参与管理动作（封禁 / 解封 / 改角色）。
 *
 * - `superadmin` 只能经运维通道调整，HTTP 接口改不动它；
 * - 同级管理员不能互相封禁：管理员只能管理普通用户，只有超级管理员能管理管理员。
 */
function blockedReason(
  user: AdminUser,
  canManageRoles: boolean
): string | null {
  if (user.role === 'superadmin') return '超级管理员只能经运维通道调整'
  if (!canManageRoles && user.role !== 'user')
    return '只有超级管理员可以管理管理员账号'
  return null
}

/** 行内「封禁」/「解封」按钮不可用的原因（本人优先说明）。 */
export function banBlockedReason(
  user: AdminUser,
  currentUserEmail: string | null,
  canManageRoles: boolean
): string | null {
  if (isSelf(user, currentUserEmail)) return '不能封禁当前登录的账号'
  return blockedReason(user, canManageRoles)
}

/** 勾选框是否可用：不能操作的行压根选不进来，避免「选了但全都跳过」。 */
export function canSelectUser(
  user: AdminUser,
  currentUserEmail: string | null,
  canManageRoles: boolean
): boolean {
  if (isSelf(user, currentUserEmail)) return false
  return blockedReason(user, canManageRoles) === null
}

/**
 * 角色下拉是否可用，以及不可用的原因。
 *
 * 已封禁的账号先解封再改角色：改角色会删掉对方会话，对一个登录不进来的账号没有意义，
 * 反而让管理员以为「改完了他就能进了」。
 */
export function roleChangeBlockReason(
  user: AdminUser,
  currentUserEmail: string | null,
  canManageRoles: boolean
): string | null {
  if (!canManageRoles) return '只有超级管理员可以调整角色'
  if (user.role === 'superadmin') return '超级管理员只能经运维通道调整'
  if (isSelf(user, currentUserEmail)) return '不能修改自己的角色'
  if (!user.is_active) return '该账号已被封禁，请先解封再修改角色'
  return null
}

/**
 * 下拉里当前选中的值。
 *
 * 只能设置 user/admin（`superadmin` 不在可选集合里），所以任何其它角色都落到 `user`；
 * 超管行根本不渲染这个下拉。
 */
export function settledRole(role: string): SettableRole {
  return role === 'admin' ? 'admin' : 'user'
}

/**
 * 建号时当前操作者能选的角色档位。
 *
 * 与后端守卫同级（只有 superadmin 能建号、且只能建低于自身等级的档）：superadmin 给
 * `['user', 'admin']`，其余登录角色给空列表（「新建用户」按钮不渲染）。这里只管易用性，
 * 后端拒绝才是最终防线；`superadmin` 永远不在可选集合（只能经运维通道授予）。
 */
export function creatableRoles(
  currentUserRole: string | null | undefined
): SettableRole[] {
  return currentUserRole === 'superadmin' ? ['user', 'admin'] : []
}

/** 行内「删除」按钮不可用的原因（本人优先说明），其余与封禁共用同一套等级规则。 */
export function deleteBlockedReason(
  user: AdminUser,
  currentUserEmail: string | null,
  canManageRoles: boolean
): string | null {
  if (isSelf(user, currentUserEmail)) return '不能删除当前登录的账号'
  // 界面层对超管行一律不可删（增减走运维通道）；后端另有供 API 调用的
  // 「超管删同级、但不是最后一个」守卫，前端禁用不改变那条防线。
  return blockedReason(user, canManageRoles)
}

/** 行内「重置链接」按钮不可用的原因：本人与已封禁优先，其余与封禁同级。 */
export function resetLinkBlockedReason(
  user: AdminUser,
  currentUserEmail: string | null,
  canManageRoles: boolean
): string | null {
  if (isSelf(user, currentUserEmail)) return '不能为当前登录账号签发重置链接'
  if (!user.is_active) return '该账号已被封禁，请先解封再签发重置链接'
  return blockedReason(user, canManageRoles)
}
