/**
 * 查询键：集中一处，失效时不会把字符串写错。
 *
 * 单独一个文件（而不是跟 Provider 放一起）：组件文件只导出组件，Fast Refresh 才不会
 * 因为「混着导出常量」而整页重挂。
 */
import type { AdminAuditParams, ToolAuditParams } from './admin'

export const queryKeys = {
  providers: ['admin', 'providers'] as const,
  /**
   * 所有提供商模型清单的前缀：**只**用于「设默认模型」这类全局写操作——后端会把其它行
   * 的 `is_default` 一并清掉，只失效单个 providerId 会让别处显示旧的「默认」徽标。
   * 必须保持是 `providerModels(id)` 的前缀，失效它才能一次覆盖每一行。
   */
  providerModelsAll: ['admin', 'provider-models'] as const,
  // 刻意**不**以 `providers` 为前缀：react-query 的 `invalidateQueries` 默认按前缀匹配，
  // 改一个提供商名称会把所有提供商的模型清单一起判失效并重取（1 次写 = 1+2N 次请求）。
  providerModels: (providerId: string) =>
    ['admin', 'provider-models', providerId] as const,
  providerPresets: ['admin', 'provider-presets'] as const,
  users: (params: {
    query: string
    status: string
    limit: number
    offset: number
  }) => ['admin', 'users', params] as const,
  /**
   * 系统配置目录（整份，六组一起）。
   *
   * 不做 `['admin', 'system-config', groupKey]` 那样的分片：保存/恢复默认改的是一项，而
   * 索引是「一次请求拿全部分组」——分片之后一次写操作要失效几个前缀，还得保证它们同步，
   * 反而更容易出现「切到另一组看到旧值」。
   */
  systemConfig: ['admin', 'system-config'] as const,
  /** 全站本月用量汇总（概览页统计卡；窗口月份由后端默认，键里不带月份参数）。 */
  usageSummary: ['admin', 'usage-summary'] as const,
  /** 管理动作审计分页：参数对象整体进键，筛选/翻页变化即换键重取。 */
  adminAudit: (params: AdminAuditParams) => ['admin', 'audit', params] as const,
  /** 工具审计分页：参数对象整体进键，与管理审计互不相干，故前缀分开。 */
  toolAudit: (params: ToolAuditParams) =>
    ['admin', 'tool-audit', params] as const,
}
