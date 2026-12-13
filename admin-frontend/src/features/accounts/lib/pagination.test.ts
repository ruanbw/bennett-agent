import { describe, expect, it } from 'vitest'
import { clampUsersOffset } from '@/lib/admin'
import {
  DEFAULT_PAGE_SIZE,
  PAGE_SIZE_OPTIONS,
  pageCountOf,
  pageItems,
  pageRangeText,
  pageWindow,
} from './pagination'

/**
 * 分页器的边界。
 *
 * 这些用例覆盖的是「列表页最容易骗人的那一屏」：页码窗口该出现哪些号、越界后该停在哪、
 * 空列表该显示什么。都是纯函数，node 环境直接跑。
 */
describe('pageWindow', () => {
  it('页数少时全列（不出现省略号）', () => {
    expect(pageWindow(1, 1)).toEqual([1])
    expect(pageWindow(2, 5)).toEqual([1, 2, 3, 4, 5])
    expect(pageWindow(5, 9)).toEqual([1, 2, 3, 4, 5, 6, 7, 8, 9])
  })

  it('页数多时保留首页、末页与当前页附近', () => {
    expect(pageWindow(1, 20)).toEqual([1, 2, 3, 20])
    expect(pageWindow(10, 20)).toEqual([1, 8, 9, 10, 11, 12, 20])
    expect(pageWindow(20, 20)).toEqual([1, 18, 19, 20])
  })

  it('span 可调：span=1 时窗口更窄', () => {
    expect(pageWindow(10, 20, 1)).toEqual([1, 9, 10, 11, 20])
  })

  it('页数为 0 时返回空（不编造一个不存在的第 1 页）', () => {
    expect(pageWindow(1, 0)).toEqual([])
    expect(pageWindow(3, -2)).toEqual([])
  })
})

describe('pageItems', () => {
  it('断档处插入 ellipsis，连续处原样输出', () => {
    expect(pageItems(1, 1)).toEqual([1])
    expect(pageItems(2, 5)).toEqual([1, 2, 3, 4, 5])
    // [1, 8, 9, 10, 11, 12, 20] → 1 与 8 之间、12 与 20 之间各一段断档
    expect(pageItems(10, 20)).toEqual([
      1,
      'ellipsis',
      8,
      9,
      10,
      11,
      12,
      'ellipsis',
      20,
    ])
  })

  it('首页与第二页相邻时不留多余的省略号', () => {
    expect(pageItems(1, 20)).toEqual([1, 2, 3, 'ellipsis', 20])
    expect(pageItems(20, 20)).toEqual([1, 'ellipsis', 18, 19, 20])
  })

  it('没有页时返回空数组', () => {
    expect(pageItems(1, 0)).toEqual([])
  })
})

describe('pageCountOf', () => {
  it('向上取整', () => {
    expect(pageCountOf(21, 20)).toBe(2)
    expect(pageCountOf(40, 20)).toBe(2)
    expect(pageCountOf(41, 20)).toBe(3)
  })

  it('空列表仍是 1 页（否则页码控件会算出 NaN）', () => {
    expect(pageCountOf(0, 20)).toBe(1)
  })

  it('非法分页大小按 1 页处理', () => {
    expect(pageCountOf(100, 0)).toBe(1)
    expect(pageCountOf(100, -20)).toBe(1)
  })
})

describe('pageRangeText', () => {
  it('给出当前页覆盖的区间与总数', () => {
    expect(pageRangeText(1, 20, 45)).toBe('第 1–20 条 / 共 45 条')
    expect(pageRangeText(2, 20, 45)).toBe('第 21–40 条 / 共 45 条')
    expect(pageRangeText(3, 20, 45)).toBe('第 41–45 条 / 共 45 条')
  })

  it('空列表只说总数，不编造区间', () => {
    expect(pageRangeText(1, 20, 0)).toBe('共 0 条')
  })

  it('页码越界时不显示一个不存在的区间', () => {
    expect(pageRangeText(5, 20, 45)).toBe('共 45 条')
  })
})

describe('clampUsersOffset', () => {
  it('总数不变时不动页码', () => {
    expect(clampUsersOffset(0, 20, 45)).toBe(0)
    expect(clampUsersOffset(20, 20, 45)).toBe(20)
    expect(clampUsersOffset(40, 20, 45)).toBe(40)
  })

  it('封掉最后一页最后一个人后夹回仍存在的最后一页', () => {
    // 21 人时第 2 页只有 1 个；封掉后总数 20，offset=20 已越界
    expect(clampUsersOffset(20, 20, 21)).toBe(20)
    expect(clampUsersOffset(20, 20, 20)).toBe(0)
  })

  it('总数变少但当前页仍存在时保留原 offset', () => {
    expect(clampUsersOffset(20, 20, 39)).toBe(20)
    expect(clampUsersOffset(40, 20, 41)).toBe(40)
  })

  it('一次少掉几页时夹到新最后一页，而不是只往回退一页', () => {
    // 100 人时第 5 页（offset=80）；只剩 30 人时最后一页是 offset=20
    expect(clampUsersOffset(80, 20, 30)).toBe(20)
  })

  it('空列表 / 非法分页大小回到第一页', () => {
    expect(clampUsersOffset(40, 20, 0)).toBe(0)
    expect(clampUsersOffset(40, 0, 100)).toBe(0)
  })

  it('负数 offset 归零（URL 被手改成 page=0 之类）', () => {
    expect(clampUsersOffset(-20, 20, 100)).toBe(0)
  })

  it('夹过的 offset 推导出的页码与区间文案一致', () => {
    const pageSize = 20
    const total = 20
    const clamped = clampUsersOffset(20, pageSize, total)
    const shownPage = Math.floor(clamped / pageSize) + 1
    expect(shownPage).toBe(1)
    expect(pageRangeText(shownPage, pageSize, total)).toBe(
      '第 1–20 条 / 共 20 条'
    )
  })
})

describe('分页常量', () => {
  it('默认每页 20，可选项包含默认值且递增', () => {
    expect(DEFAULT_PAGE_SIZE).toBe(20)
    expect(PAGE_SIZE_OPTIONS).toContain(DEFAULT_PAGE_SIZE)
    const sorted = [...PAGE_SIZE_OPTIONS].sort((a, b) => a - b)
    expect([...PAGE_SIZE_OPTIONS]).toEqual(sorted)
  })
})
