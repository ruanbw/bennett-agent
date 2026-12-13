import { Fragment, useCallback, useMemo, useState } from 'react'
import { useQuery, useQueryClient } from '@tanstack/react-query'
import {
  type ColumnDef,
  type ExpandedState,
  flexRender,
  getCoreRowModel,
  getExpandedRowModel,
  useReactTable,
} from '@tanstack/react-table'
import {
  AlertTriangle,
  ChevronDown,
  ChevronRight,
  Inbox,
  Loader2,
  Pencil,
  Plus,
  PlugZap,
  RefreshCw,
  Search as SearchIcon,
  Trash2,
  X,
} from 'lucide-react'
import { toast } from 'sonner'
import {
  deleteModel,
  deleteProvider,
  describeFailure,
  describeProviderSync,
  listProviders,
  setProviderModelsEnabled,
  syncProvider,
  testProvider,
  updateModel,
  type AdminModel,
  type AdminProvider,
} from '@/lib/admin'
import { queryKeys } from '@/lib/query-keys'
import { cn } from '@/lib/utils'
import { Alert, AlertDescription } from '@/components/ui/alert'
import { Badge } from '@/components/ui/badge'
import { Button } from '@/components/ui/button'
import { Card, CardContent, CardHeader } from '@/components/ui/card'
import { Input } from '@/components/ui/input'
import {
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableHeader,
  TableRow,
} from '@/components/ui/table'
import { ConfirmDialog } from '@/components/confirm-dialog'
import { Header } from '@/components/layout/header'
import { Main } from '@/components/layout/main'
import { ProfileDropdown } from '@/components/profile-dropdown'
import { Search } from '@/components/search'
import { ThemeSwitch } from '@/components/theme-switch'
import { ModelDetailDialog } from './components/model-detail-dialog'
import { ModelDialog, type ModelDialogTarget } from './components/model-dialog'
import { ModelsPanel } from './components/models-panel'
import { ProviderDialog } from './components/provider-dialog'
import { describeAuthStyle } from './lib/labels'

/** 最近一次动作的就地反馈：挂在对应提供商的行上，切换页面也不必去找 toast。 */
type ActionResult = {
  providerId: string
  tone: 'success' | 'error'
  message: string
}

/** 「全部启用 / 全部停用」的待确认对象。 */
type PendingBulk = {
  provider: AdminProvider
  enabled: boolean
}

/**
 * 模型提供商管理。
 *
 * ## 为什么是两个层级的表（而不是一张大表 + 筛选）
 *
 * 提供商是「配置单位」，模型是它的从属数据，一次管理动作只针对一个提供商（同步、测试
 * 连接、编辑密钥）。所以主表是提供商，展开某一行才看到它下面的模型子表——与后台里
 * 「订单 → 订单明细」「角色 → 权限」同一套心智模型。
 *
 * ## 状态归属
 *
 * - 主表的行模型与展开状态：`@tanstack/react-table`；
 * - 每个提供商的模型清单：`@tanstack/react-query` 按 providerId 缓存，且**只在展开时**
 *   请求——挂载即对全部提供商各发一条「拉全量模型」的请求，打开后台就是 1+N 次请求，
 *   而收起行只需列表接口一并返回的两个计数（`model_count` / `enabled_model_count`）；
 * - 动作反馈：`toast` 报结果，测试 / 同步的完整文案同时就地写在该行上（`describeProviderSync`
 *   会说明新模型默认未启用、上游未返回的模型不会被删）。
 *
 * ## 展开行为
 *
 * 允许多行同时展开：同一时间只好一个提供商管理的假设并不成立（对齐两份提供商的模型清单
 * 是常见需求），而模型清单按 providerId 缓存，多展开也不会多请求。每个展开区的过滤词由
 * `key={provider.id}` 隔离，不会串。
 */
export function Providers() {
  const queryClient = useQueryClient()

  const [query, setQuery] = useState('')
  const [expanded, setExpanded] = useState<ExpandedState>({})
  /** 同一时间只挂一个动作 key（`test:<id>`、`model-default:<id>`），用于按钮 spinner。 */
  const [busy, setBusy] = useState<string | null>(null)
  const [actionResult, setActionResult] = useState<ActionResult | null>(null)

  const [providerDialogOpen, setProviderDialogOpen] = useState(false)
  const [editingProvider, setEditingProvider] = useState<AdminProvider | null>(
    null
  )
  const [modelDialogTarget, setModelDialogTarget] =
    useState<ModelDialogTarget | null>(null)
  const [detailModel, setDetailModel] = useState<AdminModel | null>(null)
  const [pendingDeleteProvider, setPendingDeleteProvider] =
    useState<AdminProvider | null>(null)
  const [pendingDeleteModel, setPendingDeleteModel] =
    useState<AdminModel | null>(null)
  const [pendingBulk, setPendingBulk] = useState<PendingBulk | null>(null)

  const providersQuery = useQuery({
    queryKey: queryKeys.providers,
    queryFn: listProviders,
  })
  const providers = useMemo(
    () => providersQuery.data ?? [],
    [providersQuery.data]
  )

  /**
   * 写操作后的失效：模型清单与提供商列表一起打掉。
   *
   * 模型的启用状态会改变列表接口里的 `enabled_model_count`，只刷新其中一个会让主表的
   * 「已启用 / 总数」停在旧值上。`providerModels` 的 key 带 providerId，所以这里只会
   * 重取这一个提供商的模型，不会牵动其它行。唯一的例外是「设默认模型」：默认全局唯一，
   * 后端会清掉其它行的 `is_default`，见 `handleSetDefault`。
   */
  const refreshProvider = useCallback(
    async (providerId: string) => {
      await Promise.all([
        queryClient.invalidateQueries({
          queryKey: queryKeys.providerModels(providerId),
        }),
        queryClient.invalidateQueries({ queryKey: queryKeys.providers }),
      ])
    },
    [queryClient]
  )

  /**
   * 统一的动作执行器：挂 busy、把失败翻译成人话并同时写进 toast 与行内反馈、返回是否成功。
   *
   * 管理动作的失败原因基本是「上游连不上 / 权限不够 / 已被别人删掉」三类，全部走同一套
   * 翻译；调用方只决定成功后要不要刷新。
   */
  const run = useCallback(
    async (
      key: string,
      providerId: string,
      action: () => Promise<void>
    ): Promise<boolean> => {
      setBusy(key)
      try {
        await action()
        return true
      } catch (err) {
        const message = describeFailure(err)
        setActionResult({ providerId, tone: 'error', message })
        toast.error(message)
        return false
      } finally {
        setBusy(null)
      }
    },
    []
  )

  const handleTest = useCallback(
    (provider: AdminProvider) => {
      void (async () => {
        await run(`test:${provider.id}`, provider.id, async () => {
          // 「连不上」是测试的预期结果之一：它自己会返回 ok:false，不是异常
          const result = await testProvider(provider.id)
          const message = result.ok
            ? `${provider.name} 连接正常，上游返回 ${result.model_count} 个模型`
            : (result.error ?? `${provider.name} 连接失败，上游未返回原因`)
          setActionResult({
            providerId: provider.id,
            tone: result.ok ? 'success' : 'error',
            message,
          })
          if (result.ok) toast.success(message)
          else toast.error(message)
        })
      })()
    },
    [run]
  )

  const handleSync = useCallback(
    (provider: AdminProvider) => {
      void (async () => {
        const ok = await run(`sync:${provider.id}`, provider.id, async () => {
          const result = await syncProvider(provider.id)
          const message = describeProviderSync(result)
          setActionResult({ providerId: provider.id, tone: 'success', message })
          toast.success(message)
        })
        if (ok) await refreshProvider(provider.id)
      })()
    },
    [refreshProvider, run]
  )

  const handleBulkEnabled = useCallback(
    (provider: AdminProvider, enabled: boolean) => {
      // 目录化提供商一次同步就是几百个模型，逐个点开关不现实；但「开放整个目录」仍是一次
      // 显式动作（新模型默认不启用，见 lib/admin.ts 的 syncProvider），所以先二次确认。
      void (async () => {
        const key = `bulk:${provider.id}:${enabled ? 'on' : 'off'}`
        const ok = await run(key, provider.id, async () => {
          const result = await setProviderModelsEnabled(provider.id, enabled)
          const message = enabled
            ? `已启用 ${result.updated} 个模型`
            : `已停用 ${result.updated} 个模型`
          setActionResult({ providerId: provider.id, tone: 'success', message })
          toast.success(message)
        })
        if (ok) await refreshProvider(provider.id)
      })()
    },
    [refreshProvider, run]
  )

  const handleToggleModel = useCallback(
    (model: AdminModel) => {
      void (async () => {
        // 停用默认模型时后端会自动取消默认，局部点改会让星标残留 → 统一重取
        const ok = await run(
          `model-toggle:${model.id}`,
          model.provider_id,
          async () => {
            await updateModel(model.id, { enabled: !model.enabled })
          }
        )
        if (ok) await refreshProvider(model.provider_id)
      })()
    },
    [refreshProvider, run]
  )

  const handleSetDefault = useCallback(
    (model: AdminModel) => {
      void (async () => {
        const ok = await run(
          `model-default:${model.id}`,
          model.provider_id,
          async () => {
            await updateModel(model.id, { is_default: true })
            const message = `已把 ${model.display_name} 设为默认模型`
            setActionResult({
              providerId: model.provider_id,
              tone: 'success',
              message,
            })
            toast.success(message)
          }
        )
        if (!ok) return
        // 默认模型全局唯一：后端会把其它提供商行的 `is_default` 一并清掉。只按选中的
        // providerId 失效，其它已展开的行会保留旧的「默认」徽标、概览页也停在旧值，
        // 所以这里失效整个模型清单前缀（它包含选中行的 scoped key，无需再单独失效）。
        await Promise.all([
          queryClient.invalidateQueries({
            queryKey: queryKeys.providerModelsAll,
          }),
          queryClient.invalidateQueries({ queryKey: queryKeys.providers }),
        ])
      })()
    },
    [queryClient, run]
  )

  const handleDeleteModel = useCallback(
    (model: AdminModel) => {
      void (async () => {
        const ok = await run(
          `model-delete:${model.id}`,
          model.provider_id,
          async () => {
            await deleteModel(model.id)
            const message = `已删除模型 ${model.model_id}`
            setActionResult({
              providerId: model.provider_id,
              tone: 'success',
              message,
            })
            toast.success(message)
          }
        )
        if (ok) await refreshProvider(model.provider_id)
      })()
    },
    [refreshProvider, run]
  )

  const handleDeleteProvider = useCallback(
    (provider: AdminProvider) => {
      void (async () => {
        const ok = await run(
          `provider-delete:${provider.id}`,
          provider.id,
          async () => {
            await deleteProvider(provider.id)
            toast.success(`已删除提供商 ${provider.name}`)
          }
        )
        if (!ok) return
        // 行本身已经不在了，行内反馈不能挂在被删掉的行上
        setActionResult((current) =>
          current?.providerId === provider.id ? null : current
        )
        await queryClient.invalidateQueries({ queryKey: queryKeys.providers })
      })()
    },
    [queryClient, run]
  )

  const filteredProviders = useMemo(() => {
    const needle = query.trim().toLowerCase()
    if (!needle) return providers
    return providers.filter(
      (provider) =>
        provider.name.toLowerCase().includes(needle) ||
        provider.slug.toLowerCase().includes(needle) ||
        provider.base_url.toLowerCase().includes(needle)
    )
  }, [providers, query])

  const columns = useMemo<ColumnDef<AdminProvider>[]>(
    () => [
      {
        id: 'expander',
        header: () => <span className='sr-only'>展开</span>,
        cell: ({ row }) => (
          <Button
            variant='ghost'
            size='icon'
            className='size-7'
            onClick={row.getToggleExpandedHandler()}
            aria-expanded={row.getIsExpanded()}
            aria-label={`${row.getIsExpanded() ? '收起' : '展开'} ${row.original.name} 的模型清单`}
          >
            {row.getIsExpanded() ? (
              <ChevronDown aria-hidden='true' />
            ) : (
              <ChevronRight aria-hidden='true' />
            )}
          </Button>
        ),
        size: 40,
      },
      {
        id: 'provider',
        header: '名称',
        accessorFn: (provider) => provider.name,
        cell: ({ row }) => {
          const provider = row.original
          return (
            <div className='min-w-0'>
              <div className='flex items-center gap-1.5'>
                <span className='text-sm font-medium'>{provider.name}</span>
                {provider.preset_key && (
                  <Badge
                    variant='secondary'
                    title={`预设：${provider.preset_key}`}
                  >
                    预设
                  </Badge>
                )}
              </div>
              <div className='mt-0.5 font-mono text-xs text-muted-foreground'>
                {provider.slug}
              </div>
            </div>
          )
        },
        size: 220,
      },
      {
        id: 'baseUrl',
        header: 'Base URL',
        accessorFn: (provider) => provider.base_url,
        cell: ({ row }) => (
          <span
            className='block max-w-64 truncate font-mono text-xs text-muted-foreground'
            title={row.original.base_url}
          >
            {row.original.base_url}
          </span>
        ),
        size: 240,
      },
      {
        id: 'authStyle',
        header: '认证方式 / 预设',
        accessorFn: (provider) => provider.auth_style,
        cell: ({ row }) => {
          const provider = row.original
          return (
            <div className='flex flex-col gap-1'>
              <span className='font-mono text-xs'>
                {describeAuthStyle(provider.auth_style)}
              </span>
              <span className='text-xs text-muted-foreground'>
                {provider.preset_key
                  ? `厂商预设：${provider.preset_key}`
                  : '自定义地址'}
              </span>
            </div>
          )
        },
        size: 180,
      },
      {
        id: 'status',
        header: '状态',
        accessorFn: (provider) => (provider.enabled ? 'enabled' : 'disabled'),
        cell: ({ row }) => {
          const provider = row.original
          if (!provider.enabled)
            return <Badge variant='secondary'>已停用</Badge>
          // 「已同步但一个都没启用」是最容易看漏的坏状态：提供商看着是开的，对话里却
          // 选不到任何模型。计数来自列表接口，写操作后统一失效重取。
          const enabledCount = provider.enabled_model_count ?? 0
          if (provider.model_count === 0)
            return <Badge variant='outline'>未同步</Badge>
          if (enabledCount === 0) {
            return (
              <Badge
                variant='outline'
                className='border-amber-500/40 text-amber-700 dark:text-amber-300'
              >
                无可用模型
              </Badge>
            )
          }
          return (
            <Badge className='bg-emerald-500/10 text-emerald-700 dark:text-emerald-300'>
              已启用
            </Badge>
          )
        },
        size: 100,
      },
      {
        id: 'models',
        header: '模型数',
        cell: ({ row }) => {
          const provider = row.original
          // 对话侧只列「提供商启用 + 模型启用」的行；后台要能管停用项，所以两个数一起写
          return (
            <span
              className='text-xs tabular-nums'
              title='只有已启用的模型才会出现在对话的模型选择器里'
            >
              {provider.enabled ? (
                (provider.enabled_model_count ?? 0)
              ) : (
                <span className='text-muted-foreground'>—</span>
              )}
              <span className='text-muted-foreground'>
                {' '}
                / {provider.model_count}
              </span>
            </span>
          )
        },
        size: 90,
      },
      {
        id: 'actions',
        header: () => <span className='block text-end'>操作</span>,
        cell: ({ row }) => {
          const provider = row.original
          const isTesting = busy === `test:${provider.id}`
          const isSyncing = busy === `sync:${provider.id}`
          const result =
            actionResult?.providerId === provider.id ? actionResult : null
          return (
            <div className='flex flex-col items-end gap-1'>
              <div className='flex items-center justify-end gap-1'>
                <Button
                  variant='outline'
                  size='sm'
                  onClick={() => handleTest(provider)}
                  disabled={busy !== null}
                  aria-label={`测试 ${provider.name} 的连接`}
                >
                  {isTesting ? (
                    <Loader2 className='animate-spin' aria-hidden='true' />
                  ) : (
                    <PlugZap aria-hidden='true' />
                  )}
                  测试
                </Button>
                <Button
                  variant='outline'
                  size='sm'
                  onClick={() => handleSync(provider)}
                  disabled={busy !== null}
                  aria-label={`同步 ${provider.name} 的模型`}
                >
                  {isSyncing ? (
                    <Loader2 className='animate-spin' aria-hidden='true' />
                  ) : (
                    <RefreshCw aria-hidden='true' />
                  )}
                  同步
                </Button>
                <Button
                  variant='ghost'
                  size='icon'
                  className='size-8'
                  onClick={() => {
                    setEditingProvider(provider)
                    setProviderDialogOpen(true)
                  }}
                  disabled={busy !== null}
                  aria-label={`编辑 ${provider.name}`}
                >
                  <Pencil aria-hidden='true' />
                </Button>
                <Button
                  variant='ghost'
                  size='icon'
                  className='size-8 text-destructive hover:bg-destructive/10 hover:text-destructive'
                  onClick={() => setPendingDeleteProvider(provider)}
                  disabled={busy !== null}
                  aria-label={`删除 ${provider.name}`}
                >
                  <Trash2 aria-hidden='true' />
                </Button>
              </div>
              {result && (
                <p
                  role='status'
                  className={cn(
                    'max-w-72 text-end text-xs break-words',
                    result.tone === 'error'
                      ? 'text-destructive'
                      : 'text-emerald-600 dark:text-emerald-400'
                  )}
                >
                  {result.message}
                </p>
              )}
            </div>
          )
        },
        size: 260,
      },
    ],
    [actionResult, busy, handleSync, handleTest]
  )

  const table = useReactTable({
    data: filteredProviders,
    columns,
    state: { expanded },
    onExpandedChange: setExpanded,
    getRowId: (provider) => provider.id,
    getRowCanExpand: () => true,
    getCoreRowModel: getCoreRowModel(),
    getExpandedRowModel: getExpandedRowModel(),
  })

  const columnCount = columns.length

  return (
    <>
      <Header fixed>
        <Search className='me-auto' />
        <ThemeSwitch />
        <ProfileDropdown />
      </Header>

      <Main className='flex flex-1 flex-col gap-4 sm:gap-6'>
        <div className='flex flex-wrap items-end justify-between gap-2'>
          <div>
            <h2 className='text-2xl font-bold tracking-tight'>模型提供商</h2>
            <p className='text-muted-foreground'>
              维护上游接口、密钥与可路由的模型清单。展开一行可以管理该提供商下的模型（启停、设默认、添加）。
            </p>
          </div>
          <Button
            onClick={() => {
              setEditingProvider(null)
              setProviderDialogOpen(true)
            }}
            disabled={busy !== null}
          >
            <Plus />
            新增提供商
          </Button>
        </div>

        {providersQuery.isError && (
          <Alert variant='destructive'>
            <AlertTriangle />
            <AlertDescription className='flex flex-wrap items-center gap-2'>
              <span className='flex-1'>
                {describeFailure(providersQuery.error)}
              </span>
              <Button
                variant='outline'
                size='sm'
                onClick={() => void providersQuery.refetch()}
                disabled={providersQuery.isFetching}
              >
                重试
              </Button>
            </AlertDescription>
          </Alert>
        )}

        <Card className='gap-0 overflow-hidden py-0'>
          <CardHeader className='flex flex-wrap items-center gap-2 border-b px-4 py-3'>
            <div className='relative w-full max-w-xs min-w-48'>
              <SearchIcon
                className='pointer-events-none absolute start-2 top-1/2 size-3.5 -translate-y-1/2 text-muted-foreground'
                aria-hidden='true'
              />
              <Input
                value={query}
                onChange={(event) => setQuery(event.target.value)}
                placeholder='按名称 / slug / 地址过滤'
                aria-label='按名称、slug 或接口地址过滤提供商'
                autoComplete='off'
                className='h-8 ps-7'
              />
              {query && (
                <button
                  type='button'
                  onClick={() => setQuery('')}
                  aria-label='清除过滤'
                  className='absolute end-2 top-1/2 -translate-y-1/2 cursor-pointer rounded p-0.5 text-muted-foreground hover:text-foreground'
                >
                  <X className='size-3.5' aria-hidden='true' />
                </button>
              )}
            </div>
            <span className='text-xs text-muted-foreground'>
              {providersQuery.isPending
                ? '正在加载…'
                : query.trim()
                  ? `匹配 ${filteredProviders.length} / ${providers.length} 个`
                  : `共 ${providers.length} 个提供商`}
            </span>
            {busy !== null && (
              <span
                role='status'
                className='ms-auto flex items-center gap-1 text-xs text-muted-foreground'
              >
                <Loader2 className='size-3 animate-spin' aria-hidden='true' />
                正在执行操作…
              </span>
            )}
          </CardHeader>

          <CardContent className='p-0'>
            <Table>
              <TableHeader>
                {table.getHeaderGroups().map((headerGroup) => (
                  <TableRow key={headerGroup.id}>
                    {headerGroup.headers.map((header) => (
                      <TableHead
                        key={header.id}
                        style={{ width: header.column.getSize() }}
                        className='whitespace-nowrap'
                      >
                        {header.isPlaceholder
                          ? null
                          : flexRender(
                              header.column.columnDef.header,
                              header.getContext()
                            )}
                      </TableHead>
                    ))}
                  </TableRow>
                ))}
              </TableHeader>
              <TableBody>
                {providersQuery.isPending ? (
                  <TableRow>
                    <TableCell
                      colSpan={columnCount}
                      className='h-32 text-center'
                    >
                      <span
                        role='status'
                        className='inline-flex items-center gap-2 text-sm text-muted-foreground'
                      >
                        <Loader2
                          className='size-4 animate-spin'
                          aria-hidden='true'
                        />
                        正在加载提供商…
                      </span>
                    </TableCell>
                  </TableRow>
                ) : filteredProviders.length === 0 ? (
                  <TableRow>
                    <TableCell
                      colSpan={columnCount}
                      className='h-32 text-center'
                    >
                      <div className='flex flex-col items-center gap-2 text-sm text-muted-foreground'>
                        <Inbox
                          className='size-6 opacity-40'
                          aria-hidden='true'
                        />
                        {/* 拉取失败时不能说「还没有配置」：那会把一次 500 说成「空配置」 */}
                        {providersQuery.isError
                          ? '提供商列表加载失败，请点上方「重试」。'
                          : query.trim()
                            ? `没有匹配「${query.trim()}」的提供商`
                            : '还没有配置任何提供商，点右上角「新增提供商」开始。'}
                        {query.trim() && (
                          <Button
                            variant='outline'
                            size='sm'
                            onClick={() => setQuery('')}
                          >
                            清除过滤
                          </Button>
                        )}
                      </div>
                    </TableCell>
                  </TableRow>
                ) : (
                  table.getRowModel().rows.map((row) => {
                    const provider = row.original
                    return (
                      // Fragment 必须带 key：兄弟行与展开行是同一对，缺 key 会在切换展开时复用错行
                      <Fragment key={row.id}>
                        <TableRow>
                          {row.getVisibleCells().map((cell) => (
                            <TableCell key={cell.id}>
                              {flexRender(
                                cell.column.columnDef.cell,
                                cell.getContext()
                              )}
                            </TableCell>
                          ))}
                        </TableRow>
                        {row.getIsExpanded() && (
                          <TableRow className='bg-muted/20 hover:bg-muted/20'>
                            <TableCell
                              colSpan={columnCount}
                              className='p-3 whitespace-normal'
                            >
                              <ModelsPanel
                                // key：同一位置换成另一个提供商时重新挂载，否则过滤词
                                // 的本地状态会跨提供商串过去
                                key={provider.id}
                                provider={provider}
                                busy={busy !== null}
                                onBulkEnabled={(enabled) =>
                                  setPendingBulk({ provider, enabled })
                                }
                                onToggleModel={handleToggleModel}
                                onSetDefault={handleSetDefault}
                                onEditModel={(model) =>
                                  setModelDialogTarget({ provider, model })
                                }
                                onShowDetail={setDetailModel}
                                onRequestDelete={setPendingDeleteModel}
                                onAddModel={() =>
                                  setModelDialogTarget({
                                    provider,
                                    model: null,
                                  })
                                }
                              />
                            </TableCell>
                          </TableRow>
                        )}
                      </Fragment>
                    )
                  })
                )}
              </TableBody>
            </Table>
          </CardContent>
        </Card>
      </Main>

      <ProviderDialog
        open={providerDialogOpen}
        onOpenChange={setProviderDialogOpen}
        provider={editingProvider}
        onSaved={() =>
          void queryClient.invalidateQueries({ queryKey: queryKeys.providers })
        }
      />

      <ModelDialog
        target={modelDialogTarget}
        onOpenChange={(open) => {
          if (!open) setModelDialogTarget(null)
        }}
        onSaved={(providerId) => void refreshProvider(providerId)}
      />

      <ModelDetailDialog
        open={detailModel !== null}
        onOpenChange={(open) => {
          if (!open) setDetailModel(null)
        }}
        model={detailModel}
        providerName={
          providers.find((p) => p.id === detailModel?.provider_id)?.name ?? ''
        }
      />

      <ConfirmDialog
        open={pendingDeleteProvider !== null}
        onOpenChange={(open) => {
          if (!open) setPendingDeleteProvider(null)
        }}
        title='删除提供商'
        desc={
          pendingDeleteProvider
            ? `「${pendingDeleteProvider.name}」及其下的全部模型将被删除，且无法恢复。`
            : ''
        }
        cancelBtnText='取消'
        confirmText='删除'
        destructive
        handleConfirm={() => {
          const target = pendingDeleteProvider
          setPendingDeleteProvider(null)
          if (target) handleDeleteProvider(target)
        }}
      />

      <ConfirmDialog
        open={pendingDeleteModel !== null}
        onOpenChange={(open) => {
          if (!open) setPendingDeleteModel(null)
        }}
        title='删除模型'
        desc={
          pendingDeleteModel
            ? `模型「${pendingDeleteModel.display_name}」将从列表中移除；下次同步仍可能重新出现。`
            : ''
        }
        cancelBtnText='取消'
        confirmText='删除'
        destructive
        handleConfirm={() => {
          const target = pendingDeleteModel
          setPendingDeleteModel(null)
          if (target) handleDeleteModel(target)
        }}
      />

      <ConfirmDialog
        open={pendingBulk !== null}
        onOpenChange={(open) => {
          if (!open) setPendingBulk(null)
        }}
        title={pendingBulk?.enabled ? '全部启用模型' : '全部停用模型'}
        desc={
          pendingBulk
            ? pendingBulk.enabled
              ? `将启用「${pendingBulk.provider.name}」下的全部模型：之后任何登录用户都能用服务端的密钥调用它们（含按 token 计价的高价模型）。`
              : `将停用「${pendingBulk.provider.name}」下的全部模型：它们会从对话的模型选择器里消失。`
            : ''
        }
        cancelBtnText='取消'
        confirmText={pendingBulk?.enabled ? '全部启用' : '全部停用'}
        destructive={!pendingBulk?.enabled}
        handleConfirm={() => {
          const target = pendingBulk
          setPendingBulk(null)
          if (target) handleBulkEnabled(target.provider, target.enabled)
        }}
      />
    </>
  )
}
