import { describe, expect, it } from 'vitest'
import { type AdminSystemConfigItem } from '@/lib/admin'
import { findSystemConfigGroup, replaceSystemConfigItem } from './catalog'
import {
  configDraftFromItem,
  configRiskNote,
  describeConfigHint,
  describeConfigPlaceholder,
  describeConfigRange,
  describeConfigSource,
  formatConfigTimestamp,
  parseConfigDraft,
} from './config-value'

/**
 * 一个默认的配置项，用例只覆写自己关心的字段。
 *
 * `help` 给一段非空文本：`configRiskNote` 的兜底分支会引用它，空串会让「没收录的 key」
 * 与「有 help 的 key」两种情况混在一起，测不出区别。
 */
function item(
  overrides: Partial<AdminSystemConfigItem> = {}
): AdminSystemConfigItem {
  return {
    key: 'CONTEXT_RESERVE_TOKENS',
    field: 'context_reserve_tokens',
    label: '预留 token',
    help: '预留给模型写回复的 token。',
    kind: 'int',
    choices: null,
    value: 8192,
    is_overridden: false,
    default_text: '8192',
    is_secret: false,
    value_hint: null,
    minimum: 0,
    maximum: 65536,
    minimum_exclusive: false,
    maximum_exclusive: false,
    risk: 'normal',
    superadmin_only: false,
    restart_required: false,
    updated_at: null,
    updated_by: null,
    ...overrides,
  }
}

describe('configDraftFromItem', () => {
  it('数字转成输入框里的字符串', () => {
    expect(configDraftFromItem(item())).toBe('8192')
    expect(configDraftFromItem(item({ kind: 'float', value: 0.5 }))).toBe('0.5')
  })

  it('布尔也如实转出（草稿是字符串，控件自己按 kind 判）', () => {
    expect(configDraftFromItem(item({ kind: 'bool', value: true }))).toBe(
      'true'
    )
  })

  it('机密项永远从空开始：后端只回掩码，预填等于假装知道明文', () => {
    expect(
      configDraftFromItem(
        item({
          kind: 'secret',
          is_secret: true,
          value: null,
          value_hint: 'tvly…a1b2',
        })
      )
    ).toBe('')
  })

  it('null 值给空串', () => {
    expect(configDraftFromItem(item({ kind: 'str', value: null }))).toBe('')
  })
})

describe('parseConfigDraft', () => {
  it('整数：合法值转成 number', () => {
    expect(parseConfigDraft(item(), '3600')).toEqual({ ok: true, value: 3600 })
    expect(
      parseConfigDraft(item({ minimum: null, maximum: null }), '-1')
    ).toEqual({
      ok: true,
      value: -1,
    })
  })

  it('整数：半截输入与小数都拒绝', () => {
    // 空串、正负号、小数点：这些都是「还没输完」，不能当 0 或截断后落库
    for (const draft of ['', ' ', '-', '+5', '12.5', '1e5', '0x10', '12abc']) {
      expect(parseConfigDraft(item(), draft).ok).toBe(false)
    }
  })

  it('整数：区间外拒绝，并说清边界', () => {
    expect(parseConfigDraft(item(), '70000')).toEqual({
      ok: false,
      message: '不能大于 65536',
    })
    expect(parseConfigDraft(item({ minimum: 360 }), '60')).toEqual({
      ok: false,
      message: '不能小于 360',
    })
  })

  it('开区间边界：gt=0 不放行 0，并提示「必须大于」', () => {
    const ratio = item({
      kind: 'float',
      value: 0.9,
      minimum: 0,
      maximum: 1,
      minimum_exclusive: true,
      maximum_exclusive: false,
    })
    expect(parseConfigDraft(ratio, '0')).toEqual({
      ok: false,
      message: '必须大于 0',
    })
    expect(parseConfigDraft(ratio, '1')).toEqual({ ok: true, value: 1 })
    expect(parseConfigDraft(ratio, '1.1')).toEqual({
      ok: false,
      message: '不能大于 1',
    })
  })

  it('小数：接受一位以上小数，拒绝科学计数法等写法', () => {
    expect(
      parseConfigDraft(item({ kind: 'float', value: 0.9 }), '0.85')
    ).toEqual({
      ok: true,
      value: 0.85,
    })
    for (const draft of ['.5', '5.', '1e5', 'abc', '']) {
      expect(parseConfigDraft(item({ kind: 'float' }), draft).ok).toBe(false)
    }
  })

  it('枚举：必须在选项内', () => {
    const enumItem = item({
      kind: 'enum',
      choices: ['compact', 'reject', 'off'],
      value: 'compact',
    })
    expect(parseConfigDraft(enumItem, 'reject')).toEqual({
      ok: true,
      value: 'reject',
    })
    expect(parseConfigDraft(enumItem, 'lenient').ok).toBe(false)
  })

  it('枚举：后端没给选项时不假装校验，交给后端拒绝', () => {
    const enumItem = item({ kind: 'enum', choices: null, value: 'x' })
    expect(parseConfigDraft(enumItem, 'x')).toEqual({ ok: true, value: 'x' })
  })

  it('机密：空值拒绝（空串会被当成一次写入，密钥就没了）', () => {
    const secretItem = item({ kind: 'secret', is_secret: true, value: null })
    expect(parseConfigDraft(secretItem, '  ').ok).toBe(false)
    expect(parseConfigDraft(secretItem, ' tvly-abc ')).toEqual({
      ok: true,
      value: 'tvly-abc',
    })
  })

  it('str / csv：允许空串，去掉首尾空白', () => {
    expect(parseConfigDraft(item({ kind: 'str' }), '   ')).toEqual({
      ok: true,
      value: '',
    })
    expect(
      parseConfigDraft(item({ kind: 'csv' }), ' X-Forwarded-For , X-Real-IP ')
    ).toEqual({
      ok: true,
      value: 'X-Forwarded-For , X-Real-IP',
    })
  })
})

describe('describeConfigRange', () => {
  it('上下限齐全时写成区间', () => {
    expect(describeConfigRange(item())).toBe('整数，0 – 65536')
  })

  it('只有一侧时只写那一侧', () => {
    expect(describeConfigRange(item({ minimum: 360, maximum: null }))).toBe(
      '整数，不小于 360'
    )
    expect(
      describeConfigRange(item({ kind: 'float', minimum: null, maximum: 1 }))
    ).toBe('小数，不大于 1')
  })

  it('开区间边界按「大于 / 小于」描述，不写成闭区间口径', () => {
    expect(
      describeConfigRange(
        item({
          kind: 'float',
          minimum: 0,
          maximum: 1,
          minimum_exclusive: true,
        })
      )
    ).toBe('小数，大于 0且不大于 1')
    expect(
      describeConfigRange(
        item({
          kind: 'float',
          minimum: null,
          maximum: 1,
          maximum_exclusive: true,
        })
      )
    ).toBe('小数，小于 1')
  })

  it('非数值项没有范围提示', () => {
    expect(
      describeConfigRange(item({ kind: 'enum', choices: ['a'] }))
    ).toBeNull()
  })
})

describe('describeConfigPlaceholder / describeConfigHint', () => {
  it('csv 的 placeholder 只给一个例子，分隔符说明放在常驻提示里', () => {
    const csvItem = item({ kind: 'csv' })
    expect(describeConfigPlaceholder(csvItem)).toBe('a,b')
    expect(describeConfigHint(csvItem)).toContain('英文逗号')
  })

  it('枚举不给常驻提示：下拉本身已经说明了怎么选', () => {
    expect(
      describeConfigHint(item({ kind: 'enum', choices: ['a'] }))
    ).toBeNull()
  })
})

describe('configRiskNote', () => {
  it('收录的 key 用这一项自己的风险说明', () => {
    const note = configRiskNote(
      item({
        key: 'AUTH_COOKIE_SECURE',
        kind: 'bool',
        label: 'cookie 只走 HTTPS',
      }),
      '关闭'
    )
    expect(note).toContain('把「cookie 只走 HTTPS」改成 关闭。')
    expect(note).toContain('Secure')
  })

  it('没收录的 key 退回该项自己的 help，而不是一句通用套话', () => {
    const note = configRiskNote(
      item({
        key: 'SOMETHING_NEW',
        label: '新开关',
        help: '这会立刻影响全部会话。',
      }),
      '开启'
    )
    expect(note).toBe('把「新开关」改成 开启。这会立刻影响全部会话。')
  })
})

describe('formatConfigTimestamp / describeConfigSource', () => {
  it('本地时区显示到分钟，解析不了就是 null', () => {
    const local = new Date(2026, 11, 13, 11, 20, 0)
    expect(formatConfigTimestamp(local.toISOString())).toBe('2026-12-13 11:20')
    expect(formatConfigTimestamp(null)).toBeNull()
    expect(formatConfigTimestamp('not-a-date')).toBeNull()
  })

  it('默认值说明当前取值，自定义说明时间与操作者', () => {
    expect(describeConfigSource(item())).toContain('默认值 8192')

    const overridden = item({
      is_overridden: true,
      updated_at: new Date(2026, 11, 13, 11, 20, 0).toISOString(),
      updated_by: 'admin@x.com',
    })
    const text = describeConfigSource(overridden)
    expect(text).toContain('2026-12-13 11:20')
    expect(text).toContain('admin@x.com')
  })

  it('只有操作者没有时间（或反之）时也不出现空占位', () => {
    expect(describeConfigSource(item({ is_overridden: true }))).toBe(
      '已在后台自定义。'
    )
    expect(
      describeConfigSource(item({ is_overridden: true, updated_by: 'a@b.c' }))
    ).toContain('由 a@b.c 修改')
  })
})

describe('findSystemConfigGroup / replaceSystemConfigItem', () => {
  const catalog = {
    groups: [
      {
        key: 'model',
        label: '模型运行时',
        description: '',
        items: [
          item(),
          item({
            key: 'CONTEXT_GUARD_MODE',
            kind: 'enum',
            choices: ['compact'],
          }),
        ],
      },
      {
        key: 'limits',
        label: '限流与配额',
        description: '',
        items: [item({ key: 'CHAT_RATE_LIMIT_PER_MINUTE', value: 30 })],
      },
    ],
  }

  it('按 key 找分组；不存在的返回 undefined', () => {
    expect(findSystemConfigGroup(catalog, 'limits')?.label).toBe('限流与配额')
    expect(findSystemConfigGroup(catalog, 'nope')).toBeUndefined()
  })

  it('原地替换一项，其它分组与项保持原引用', () => {
    const updated = item({
      key: 'CHAT_RATE_LIMIT_PER_MINUTE',
      value: 60,
      is_overridden: true,
    })
    const next = replaceSystemConfigItem(catalog, updated)

    expect(findSystemConfigGroup(next, 'limits')?.items[0].value).toBe(60)
    // 只换内容，不动其余两组的引用：否则整页会跟着重渲染
    expect(next.groups[0]).toBe(catalog.groups[0])
    expect(next.groups[1].items).not.toBe(catalog.groups[1].items)
    // 传进来的目录不该被改写
    expect(findSystemConfigGroup(catalog, 'limits')?.items[0].value).toBe(30)
  })

  it('目录里没有这个 key 时原样返回（不凭空插入）', () => {
    const next = replaceSystemConfigItem(catalog, item({ key: 'UNKNOWN_KEY' }))
    expect(next).toBe(catalog)
  })
})
