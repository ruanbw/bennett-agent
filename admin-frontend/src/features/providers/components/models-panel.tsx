import { useQuery } from '@tanstack/react-query'
import {
  listProviderModels,
  type AdminModel,
  type AdminProvider,
} from '@/lib/admin'
import { queryKeys } from '@/lib/query-keys'
import { ModelsArea } from './models-area'

export interface ModelsPanelProps {
  provider: AdminProvider
  busy: boolean
  onBulkEnabled: (enabled: boolean) => void
  onToggleModel: (model: AdminModel) => void
  onSetDefault: (model: AdminModel) => void
  onEditModel: (model: AdminModel) => void
  onShowDetail: (model: AdminModel) => void
  onRequestDelete: (model: AdminModel) => void
  onAddModel: () => void
}

/**
 * 展开行里的模型清单：**只在自己被挂载时**（= 该行展开）才拉一次全量模型。
 *
 * 这个查询刻意不提到页面顶层用 `useQueries` 一次性铺开：那样打开后台就是 1+N 次请求，
 * 而收起的行只需要列表接口一并返回的两个计数（`model_count` / `enabled_model_count`）。
 * 挂在子组件里还有个副作用是好的——key 带 providerId，写操作后按 providerId 失效即可，
 * 只有展开的那几行会重取。
 */
export function ModelsPanel({
  provider,
  busy,
  onBulkEnabled,
  onToggleModel,
  onSetDefault,
  onEditModel,
  onShowDetail,
  onRequestDelete,
  onAddModel,
}: ModelsPanelProps) {
  const query = useQuery({
    queryKey: queryKeys.providerModels(provider.id),
    queryFn: () => listProviderModels(provider.id),
  })

  return (
    <ModelsArea
      provider={provider}
      models={query.data ?? []}
      // 有缓存数据时不显示加载态：重取期间继续展示旧清单，比闪一下骨架更稳
      loading={query.isPending}
      error={query.isError ? query.error : null}
      onRetry={() => void query.refetch()}
      busy={busy}
      onBulkEnabled={onBulkEnabled}
      onToggleModel={onToggleModel}
      onSetDefault={onSetDefault}
      onEditModel={onEditModel}
      onShowDetail={onShowDetail}
      onRequestDelete={onRequestDelete}
      onAddModel={onAddModel}
    />
  )
}
