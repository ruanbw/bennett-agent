import { describe, expect, it } from 'vitest'
import { buildAdminAuditQuery, buildToolAuditQuery } from '@/lib/admin'
import {
  APPROVAL_SOURCE_FILTER_VALUES,
  actorDisplayLabel,
  approvalSourceLabel,
  argsHashPrefix,
  datetimeLocalToIso,
  formatAuditTime,
  formatDurationMs,
  resultStatusLabel,
  riskLevelLabel,
  shortenId,
} from './audit-format'

/**
 * 审计页纯逻辑的边界。
 *
 * 测的是最容易骗人的三处：标签映射有没有对齐后端语义（对错位会把「续跑拒绝」
 * 显示成「续跑批准」，审计页上这是方向性错误）、截断展示有没有把全量哈希露出来、
 * 分页/筛选参数构造有没有把后端的原名写错或把 0 偏移吞掉。
 */
describe('approvalSourceLabel（审批来源）', () => {
  it('四个后端取值各有中文标签，与 app/db/models/tool_audit.py 的语义对齐', () => {
    expect(approvalSourceLabel('preauthorized')).toBe('预授权直行')
    expect(approvalSourceLabel('approved')).toBe('续跑批准')
    expect(approvalSourceLabel('denied')).toBe('续跑拒绝')
    expect(approvalSourceLabel('deferred')).toBe('本轮暂缓')
  })

  it('筛选下拉的取值集就是后端 pattern 的四值（不多不少）', () => {
    expect([...APPROVAL_SOURCE_FILTER_VALUES]).toEqual([
      'preauthorized',
      'approved',
      'denied',
      'deferred',
    ])
  })

  it('未知取值原样显示，不吞成空白', () => {
    expect(approvalSourceLabel('something-new')).toBe('something-new')
  })
})

describe('resultStatusLabel（结果状态）', () => {
  it('四个后端取值各有中文标签', () => {
    expect(resultStatusLabel('success')).toBe('成功')
    expect(resultStatusLabel('error')).toBe('失败')
    expect(resultStatusLabel('denied')).toBe('已拒绝（未执行）')
    expect(resultStatusLabel('deferred')).toBe('已暂缓（未执行）')
  })

  it('未知取值原样显示', () => {
    expect(resultStatusLabel('timeout')).toBe('timeout')
  })
})

describe('riskLevelLabel（风险等级）', () => {
  it('与 RiskLevel 四档对齐', () => {
    expect(riskLevelLabel('read_only')).toBe('只读')
    expect(riskLevelLabel('interactive')).toBe('交互确认')
    expect(riskLevelLabel('safe_write')).toBe('安全写入')
    expect(riskLevelLabel('dangerous')).toBe('危险')
  })

  it('未知取值原样显示', () => {
    expect(riskLevelLabel('extreme')).toBe('extreme')
  })
})

describe('actorDisplayLabel（操作者）', () => {
  it('有邮箱快照时显示邮箱', () => {
    expect(actorDisplayLabel('admin@example.com')).toBe('admin@example.com')
  })

  it('无操作者身份（null/空/纯空白）显示「系统/脚本」', () => {
    expect(actorDisplayLabel(null)).toBe('系统/脚本')
    expect(actorDisplayLabel(undefined)).toBe('系统/脚本')
    expect(actorDisplayLabel('')).toBe('系统/脚本')
    expect(actorDisplayLabel('   ')).toBe('系统/脚本')
  })
})

describe('argsHashPrefix（参数摘要截断）', () => {
  it('64 位 sha256 只露前 8 位加省略号，绝不露全量', () => {
    const hash =
      '0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef'
    const shown = argsHashPrefix(hash)
    expect(shown).toBe('01234567…')
    expect(shown).not.toContain(hash.slice(8, 16))
  })

  it('短于等于 8 位时原样显示（不编造省略号）', () => {
    expect(argsHashPrefix('abc123')).toBe('abc123')
    expect(argsHashPrefix('01234567')).toBe('01234567')
  })

  it('空值给占位符', () => {
    expect(argsHashPrefix('')).toBe('—')
    expect(argsHashPrefix(null)).toBe('—')
    expect(argsHashPrefix(undefined)).toBe('—')
  })
})

describe('shortenId（标识截短）', () => {
  it('超过 8 位只露前 8 位；不超原样', () => {
    expect(shortenId('123e4567-e89b-12d3-a456-426614174000')).toBe('123e4567…')
    expect(shortenId('short')).toBe('short')
    expect(shortenId('12345678')).toBe('12345678')
  })

  it('可调上限（目标 id 用 12 位）', () => {
    expect(shortenId('system_config_item_key', 12)).toBe('system_confi…')
  })

  it('空值给占位符', () => {
    expect(shortenId(null)).toBe('—')
    expect(shortenId('')).toBe('—')
  })
})

describe('formatDurationMs（耗时）', () => {
  it('毫秒整数原样带单位；0 不吞', () => {
    expect(formatDurationMs(0)).toBe('0 ms')
    expect(formatDurationMs(1234)).toBe('1234 ms')
  })

  it('未执行（null）给占位符', () => {
    expect(formatDurationMs(null)).toBe('—')
    expect(formatDurationMs(undefined)).toBe('—')
  })
})

describe('formatAuditTime（时间展示）', () => {
  it('合法 ISO 渲染成 YYYY-MM-DD HH:mm:ss 的形状', () => {
    expect(formatAuditTime('2026-01-13T08:00:00.000Z')).toMatch(
      /^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}$/
    )
  })

  it('空/非法值给占位符而不是 Invalid Date', () => {
    expect(formatAuditTime('')).toBe('—')
    expect(formatAuditTime(null)).toBe('—')
    expect(formatAuditTime('not-a-date')).toBe('—')
  })
})

describe('datetimeLocalToIso（时间窗输入转换）', () => {
  it('空与半截输入不发送（undefined），不猜时刻', () => {
    expect(datetimeLocalToIso('')).toBeUndefined()
    expect(datetimeLocalToIso('   ')).toBeUndefined()
    expect(datetimeLocalToIso(null)).toBeUndefined()
    expect(datetimeLocalToIso('abc')).toBeUndefined()
  })

  it('完整的 datetime-local 值转成 ISO 瞬间', () => {
    expect(datetimeLocalToIso('2026-01-13T08:00')).toBe(
      new Date('2026-01-13T08:00').toISOString()
    )
  })
})

describe('buildAdminAuditQuery（管理审计参数构造）', () => {
  it('没有参数时返回空串（不带裸 `?`）', () => {
    expect(buildAdminAuditQuery({})).toBe('')
    expect(buildAdminAuditQuery({ action: '  ', target_type: '' })).toBe('')
  })

  it('参数名与后端 query 逐字一致（含 actor_user_id 与 start/end）', () => {
    expect(
      buildAdminAuditQuery({
        action: 'user.ban',
        target_type: 'user',
        actor_user_id: '123e4567-e89b-12d3-a456-426614174000',
        start: '2026-01-01T00:00:00Z',
        end: '2026-02-01T00:00:00Z',
        limit: 20,
        offset: 40,
      })
    ).toBe(
      '?action=user.ban&target_type=user&actor_user_id=123e4567-e89b-12d3-a456-426614174000' +
        '&start=2026-01-01T00%3A00%3A00Z&end=2026-02-01T00%3A00%3A00Z&limit=20&offset=40'
    )
  })

  it('文本参数 trim 后发送；offset=0 不被当假值吞掉（第一页）', () => {
    expect(
      buildAdminAuditQuery({ action: '  user.ban  ', limit: 20, offset: 0 })
    ).toBe('?action=user.ban&limit=20&offset=0')
  })

  it('不发明参数名：时间窗是 start/end 而不是别的名字', () => {
    const query = buildAdminAuditQuery({ start: '2026-01-01T00:00:00Z' })
    expect(query).toContain('start=')
    expect(query).not.toContain('created_from=')
  })
})

describe('buildToolAuditQuery（工具审计参数构造）', () => {
  it('没有参数时返回空串', () => {
    expect(buildToolAuditQuery({})).toBe('')
    expect(buildToolAuditQuery({ tool_name: ' ', user_id: '' })).toBe('')
  })

  it('参数名与后端 query 逐字一致（含 created_from/created_to）', () => {
    expect(
      buildToolAuditQuery({
        user_id: '123e4567-e89b-12d3-a456-426614174000',
        tool_name: 'tavily_search',
        approval_source: 'approved',
        created_from: '2026-01-01T00:00:00Z',
        created_to: '2026-02-01T00:00:00Z',
        limit: 50,
        offset: 0,
      })
    ).toBe(
      '?user_id=123e4567-e89b-12d3-a456-426614174000&tool_name=tavily_search' +
        '&approval_source=approved&created_from=2026-01-01T00%3A00%3A00Z' +
        '&created_to=2026-02-01T00%3A00%3A00Z&limit=50&offset=0'
    )
  })

  it('工具名含 MCP 前缀原样发送并编码', () => {
    expect(buildToolAuditQuery({ tool_name: 'srv__my tool' })).toBe(
      '?tool_name=srv__my+tool'
    )
  })
})
