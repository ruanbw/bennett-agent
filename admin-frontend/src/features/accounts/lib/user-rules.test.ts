import { describe, expect, it } from 'vitest'
import { type AdminUser } from '@/lib/admin'
import {
  creatableRoles,
  deleteBlockedReason,
  resetLinkBlockedReason,
} from './user-rules'

/**
 * 行级操作资格的纯函数规则：与后端守卫同级镜像。
 *
 * 组件交互（按钮点击、对话框状态机）没有 jsdom 环境，不在这里测；这里锁死的是
 * 「该不该亮按钮、为什么灰掉」这类纯裁决——它们错了的症状是管理员绕一圈才吃到后端拒绝。
 */

function makeUser(overrides: Partial<AdminUser> = {}): AdminUser {
  return {
    id: 'u-1',
    email: 'target@example.com',
    is_active: true,
    is_superuser: false,
    is_verified: true,
    role: 'user',
    ...overrides,
  }
}

const ADMIN_OPERATOR = false // canManageRoles: 不是 superadmin 的普通管理员
const SUPER_OPERATOR = true

describe('creatableRoles', () => {
  it('只有 superadmin 能建号，给 user/admin 两档', () => {
    expect(creatableRoles('superadmin')).toEqual(['user', 'admin'])
  })

  it('普通管理员、普通用户与未知身份都不可建（空列表 → 按钮不渲染）', () => {
    expect(creatableRoles('admin')).toEqual([])
    expect(creatableRoles('user')).toEqual([])
    expect(creatableRoles('superAdmin')).toEqual([]) // 大小写不一致的脏值按无权限处理
    expect(creatableRoles(null)).toEqual([])
    expect(creatableRoles(undefined)).toEqual([])
  })

  it('superadmin 永远不可选（只能经运维通道授予）', () => {
    expect(creatableRoles('superadmin')).not.toContain('superadmin')
  })
})

describe('deleteBlockedReason', () => {
  it('不能删自己（邮箱大小写不敏感）', () => {
    const me = makeUser({ email: 'Me@Example.com' })
    expect(deleteBlockedReason(me, 'me@example.com', SUPER_OPERATOR)).toBe(
      '不能删除当前登录的账号'
    )
  })

  it('超管行在界面上不可删；普通管理员也不能删管理员', () => {
    expect(
      deleteBlockedReason(
        makeUser({ role: 'superadmin' }),
        null,
        SUPER_OPERATOR
      )
    ).toBe('超级管理员只能经运维通道调整')
    expect(
      deleteBlockedReason(makeUser({ role: 'admin' }), null, ADMIN_OPERATOR)
    ).toBe('只有超级管理员可以管理管理员账号')
  })

  it('等级允许的组合放行：admin 删 user、超管删 admin/user', () => {
    expect(
      deleteBlockedReason(makeUser({ role: 'user' }), null, ADMIN_OPERATOR)
    ).toBeNull()
    expect(
      deleteBlockedReason(makeUser({ role: 'admin' }), null, SUPER_OPERATOR)
    ).toBeNull()
    expect(
      deleteBlockedReason(makeUser({ role: 'user' }), null, SUPER_OPERATOR)
    ).toBeNull()
  })
})

describe('resetLinkBlockedReason', () => {
  it('已封禁账号拒绝签发（先解封），即使等级允许', () => {
    const banned = makeUser({ is_active: false })
    expect(resetLinkBlockedReason(banned, null, ADMIN_OPERATOR)).toBe(
      '该账号已被封禁，请先解封再签发重置链接'
    )
  })

  it('不能给自己签发', () => {
    const me = makeUser({ email: 'me@example.com' })
    expect(resetLinkBlockedReason(me, 'me@example.com', SUPER_OPERATOR)).toBe(
      '不能为当前登录账号签发重置链接'
    )
  })

  it('等级规则与封禁同级：超管行不可签发，admin 不能给同级签发', () => {
    expect(
      resetLinkBlockedReason(
        makeUser({ role: 'superadmin' }),
        null,
        SUPER_OPERATOR
      )
    ).toBe('超级管理员只能经运维通道调整')
    expect(
      resetLinkBlockedReason(makeUser({ role: 'admin' }), null, ADMIN_OPERATOR)
    ).toBe('只有超级管理员可以管理管理员账号')
  })

  it('等级允许且正常状态时放行', () => {
    expect(
      resetLinkBlockedReason(makeUser({ role: 'user' }), null, ADMIN_OPERATOR)
    ).toBeNull()
    expect(
      resetLinkBlockedReason(makeUser({ role: 'admin' }), null, SUPER_OPERATOR)
    ).toBeNull()
  })
})
