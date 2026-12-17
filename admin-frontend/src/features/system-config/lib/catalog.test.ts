import { describe, expect, it } from 'vitest'
import { type AdminSystemConfigItem } from '@/lib/admin'
import { canEditSystemConfigGroup, canEditSystemConfigItem } from './catalog'

describe('canEditSystemConfigGroup', () => {
  it('安全组只允许 superadmin 编辑', () => {
    expect(canEditSystemConfigGroup('security', 'admin')).toBe(false)
    expect(canEditSystemConfigGroup('security', 'user')).toBe(false)
    expect(canEditSystemConfigGroup('security', null)).toBe(false)
    expect(canEditSystemConfigGroup('security', 'superadmin')).toBe(true)
  })

  it('其余分组 admin 即可编辑', () => {
    expect(canEditSystemConfigGroup('model', 'admin')).toBe(true)
    expect(canEditSystemConfigGroup('limits', 'admin')).toBe(true)
    expect(canEditSystemConfigGroup('sandbox', 'admin')).toBe(true)
  })
})

describe('canEditSystemConfigItem', () => {
  const item = (
    superadmin_only: boolean
  ): Pick<AdminSystemConfigItem, 'superadmin_only'> => ({ superadmin_only })

  it('后端标记 superadmin_only 的项对 admin 只读、对 superadmin 可编辑', () => {
    expect(canEditSystemConfigItem(item(true), 'admin')).toBe(false)
    expect(canEditSystemConfigItem(item(true), 'user')).toBe(false)
    expect(canEditSystemConfigItem(item(true), null)).toBe(false)
    expect(canEditSystemConfigItem(item(true), 'superadmin')).toBe(true)
  })

  it('普通配置项 admin 可编辑（limits 组里的认证限流由后端按项标记）', () => {
    expect(canEditSystemConfigItem(item(false), 'admin')).toBe(true)
    expect(canEditSystemConfigItem(item(false), 'user')).toBe(true)
  })
})
