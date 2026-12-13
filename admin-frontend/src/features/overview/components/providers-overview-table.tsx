import type { AdminModel, AdminProvider } from '@/lib/admin'
import { Badge } from '@/components/ui/badge'
import {
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableHeader,
  TableRow,
} from '@/components/ui/table'

type ProvidersOverviewTableProps = {
  providers: AdminProvider[]
  loading: boolean
  stateByProvider: Map<string, { models: AdminModel[] | null; error: unknown }>
}

/** 概览里的只读提供商表；每行展示状态、可用模型数与默认模型。 */
export function ProvidersOverviewTable({
  providers,
  loading,
  stateByProvider,
}: ProvidersOverviewTableProps) {
  return (
    <Table>
      <TableHeader>
        <TableRow>
          <TableHead>提供商</TableHead>
          <TableHead>状态</TableHead>
          <TableHead>可用模型</TableHead>
          <TableHead>默认模型</TableHead>
        </TableRow>
      </TableHeader>
      <TableBody>
        {loading ? (
          <TableRow>
            <TableCell
              colSpan={4}
              className='h-24 text-center text-muted-foreground'
            >
              正在加载提供商…
            </TableCell>
          </TableRow>
        ) : providers.length === 0 ? (
          <TableRow>
            <TableCell
              colSpan={4}
              className='h-24 text-center text-muted-foreground'
            >
              还没有配置任何提供商。
            </TableCell>
          </TableRow>
        ) : (
          providers.map((provider) => {
            const state = stateByProvider.get(provider.id)
            const list = state?.models ?? null
            const enabledModels = list?.filter((model) => model.enabled) ?? []
            const providerDefault = enabledModels.find(
              (model) => model.is_default
            )

            return (
              <TableRow key={provider.id}>
                <TableCell>
                  <div className='font-medium'>{provider.name}</div>
                  <div className='mt-0.5 font-mono text-xs text-muted-foreground'>
                    {provider.slug}
                  </div>
                </TableCell>
                <TableCell>
                  <ProviderStatus
                    provider={provider}
                    enabledModels={enabledModels.length}
                    loaded={list != null}
                    failed={state?.error != null}
                  />
                </TableCell>
                <TableCell className='tabular-nums'>
                  {list == null ? (
                    <span
                      className={
                        state?.error != null
                          ? 'text-destructive'
                          : 'text-muted-foreground'
                      }
                    >
                      {state?.error != null ? '拉取失败' : '统计中…'}
                    </span>
                  ) : (
                    <>
                      {provider.enabled ? (
                        enabledModels.length
                      ) : (
                        <span className='text-muted-foreground'>—</span>
                      )}
                      <span className='text-muted-foreground'>
                        {' '}
                        / {list.length}
                      </span>
                    </>
                  )}
                </TableCell>
                <TableCell>
                  {providerDefault ? (
                    providerDefault.display_name
                  ) : (
                    <span className='text-muted-foreground'>
                      {list == null ? '—' : '未设置'}
                    </span>
                  )}
                </TableCell>
              </TableRow>
            )
          })
        )}
      </TableBody>
    </Table>
  )
}

function ProviderStatus({
  provider,
  enabledModels,
  loaded,
  failed,
}: {
  provider: AdminProvider
  enabledModels: number
  /** 模型清单是否已到手；没到手就不下「无可用模型」的结论。 */
  loaded: boolean
  failed: boolean
}) {
  if (!provider.enabled) return <Badge variant='secondary'>已停用</Badge>
  if (failed) return <Badge variant='secondary'>清单拉取失败</Badge>
  if (!loaded) return <Badge variant='secondary'>检查中</Badge>
  if (enabledModels === 0) return <Badge variant='outline'>无可用模型</Badge>
  return <Badge>正常</Badge>
}
