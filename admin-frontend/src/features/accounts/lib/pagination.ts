/**
 * 分页器的纯逻辑：页码窗口、区间文案与 offset 夹取。
 *
 * 单独成文件是为了能在 node 环境的 vitest 里直接测（仓库不装 jsdom，也不跑组件测试）。
 */

/** 每页条数可选值：与 URL 搜索参数的 `pageSize`（1–200）兼容。 */
export const PAGE_SIZE_OPTIONS = [20, 50, 100] as const

/** 默认每页条数：与路由 schema 里的默认值保持一致。 */
export const DEFAULT_PAGE_SIZE = 20

export function pageWindow(
  page: number,
  pageCount: number,
  span = 2
): number[] {
  if (pageCount <= 0) return []
  if (pageCount <= 5 + span * 2) {
    return Array.from({ length: pageCount }, (_, i) => i + 1)
  }

  const start = Math.max(2, page - span)
  const end = Math.min(pageCount - 1, page + span)
  const pages = [1]
  for (let i = start; i <= end; i += 1) pages.push(i)
  pages.push(pageCount)
  return pages
}

/** 页码窗口里断档处用省略号占位，渲染层不用自己算差值。 */
export type PageItem = number | 'ellipsis'

export function pageItems(
  page: number,
  pageCount: number,
  span = 2
): PageItem[] {
  const window = pageWindow(page, pageCount, span)
  const items: PageItem[] = []
  window.forEach((value, index) => {
    const previous = window[index - 1]
    if (previous !== undefined && value - previous > 1) items.push('ellipsis')
    items.push(value)
  })
  return items
}

/**
 * 分页大小 → 总页数。总数为 0 时仍是 1 页：界面要显示「第 1 页 / 共 1 页」而不是 0 页，
 * 否则「下一页」之类控件的禁用条件会退化成对 NaN/0 的判断。
 */
export function pageCountOf(total: number, pageSize: number): number {
  if (pageSize <= 0) return 1
  return Math.max(1, Math.ceil(total / pageSize))
}

/** 当前页覆盖的区间文案：「第 6–10 条 / 共 21 条」。空列表不编造区间。 */
export function pageRangeText(
  page: number,
  pageSize: number,
  total: number
): string {
  if (total <= 0) return '共 0 条'
  const from = (page - 1) * pageSize + 1
  if (from > total) return `共 ${total} 条`
  const to = Math.min(page * pageSize, total)
  return `第 ${from}–${to} 条 / 共 ${total} 条`
}
