import { describe, expect, it } from 'vitest'

import { canEditSystemConfigGroup } from './catalog'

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
