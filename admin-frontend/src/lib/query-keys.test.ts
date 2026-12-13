import { describe, expect, it } from 'vitest'
import { queryKeys } from './query-keys'

/**
 * 失效边界的唯一不变量：`providerModelsAll` 必须**是**每条 `providerModels(id)` 的前缀。
 *
 * 「设默认模型」按这条前缀失效（后端会清掉其它提供商的 `is_default`）；前缀一旦不再
 * 覆盖单行 key，其它展开的行就会继续显示旧的「默认」徽标。
 */
describe('providerModelsAll', () => {
  it('是 providerModels(id) 的前缀，且比单行 key 宽', () => {
    for (const providerId of ['provider-a', 'provider-b']) {
      const scoped = queryKeys.providerModels(providerId)
      expect(scoped.slice(0, queryKeys.providerModelsAll.length)).toEqual([
        ...queryKeys.providerModelsAll,
      ])
      // 反向不成立：单行失效不该扫全表，所以两个 key 不能相等
      expect(scoped.length).toBeGreaterThan(queryKeys.providerModelsAll.length)
    }
  })
})
