import { useEffect } from 'react'
import { clampUsersOffset } from '@/lib/admin'

/**
 * 分页越界纠正（管理审计/工具审计共用）：与用户页同一套处理，借助
 * `clampUsersOffset` 把已不存在的 offset 夹回仍存在的最后一页，再回调让调用方
 * 把纠正后的页码写回 URL——只夹渲染不改地址的话，刷新后又回到空页。
 *
 * 只读审计页的总数只随筛选变化（筛选变化都会把页码重置为 1），实际越界只会来自
 * 手改 URL 或分享了一条页码已过期的链接；保留这层兜底是为那两个入口。
 * `settled` 为假时（取数中、或 `keepPreviousData` 还在用上一页数据）不纠正，
 * 否则刚翻页就会被上一页的总数误判越界弹回去。
 */
export function useClampedPage(args: {
  requestedOffset: number
  pageSize: number
  total: number
  settled: boolean
  onCorrectedPage: (page: number) => void
}): number {
  const { requestedOffset, pageSize, total, settled, onCorrectedPage } = args
  const clampedOffset = settled
    ? clampUsersOffset(requestedOffset, pageSize, total)
    : requestedOffset
  const shownPage = Math.floor(clampedOffset / pageSize) + 1

  useEffect(() => {
    if (!settled) return
    if (clampedOffset === requestedOffset) return
    onCorrectedPage(shownPage)
  }, [clampedOffset, onCorrectedPage, requestedOffset, settled, shownPage])

  return shownPage
}
