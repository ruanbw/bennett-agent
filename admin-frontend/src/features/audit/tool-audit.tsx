import { useCallback, useMemo } from 'react'
import { keepPreviousData, useQuery } from '@tanstack/react-query'
import { getRouteApi } from '@tanstack/react-router'
import { AlertTriangle } from 'lucide-react'
import {
  describeFailure,
  listToolAudit,
  type ToolApprovalSource,
  type ToolAuditParams,
} from '@/lib/admin'
import { queryKeys } from '@/lib/query-keys'
import { Alert, AlertDescription, AlertTitle } from '@/components/ui/alert'
import { Button } from '@/components/ui/button'
import { Header } from '@/components/layout/header'
import { Main } from '@/components/layout/main'
import { ProfileDropdown } from '@/components/profile-dropdown'
import { Search } from '@/components/search'
import { ThemeSwitch } from '@/components/theme-switch'
import { DEFAULT_PAGE_SIZE } from '../accounts/lib/pagination'
import { AuditPagination } from './components/audit-pagination'
import { ToolAuditTable } from './components/tool-audit-table'
import { ToolAuditToolbar } from './components/tool-audit-toolbar'
import { datetimeLocalToIso } from './lib/audit-format'
import { useClampedPage } from './lib/use-clamped-page'

const toolAuditRoute = getRouteApi('/_authenticated/tool-audit')

/**
 * 工具审计（只读）：每次受管工具调用的审批与执行结局（来源×结果×耗时）。
 *
 * 隐私边界：参数只显示哈希前 8 位与键名——后端不存参数值（见
 * `app/services/tool_audit.py` 的隐私契约），这页同样没有任何可展开看参数值的入口。
 * 全站守卫在 `_authenticated` 路由层，与后端 `current_admin` 守卫同级。
 */
export function ToolAudit() {
  const search = toolAuditRoute.useSearch()
  const navigate = toolAuditRoute.useNavigate()

  const userId = search.userId ?? ''
  const toolName = search.toolName ?? ''
  const approvalSource: ToolApprovalSource | '' = search.approvalSource ?? ''
  const createdFrom = search.createdFrom ?? ''
  const createdTo = search.createdTo ?? ''
  const page = search.page ?? 1
  const pageSize = search.pageSize ?? DEFAULT_PAGE_SIZE

  const requestedOffset = (page - 1) * pageSize
  const params: ToolAuditParams = {
    ...(userId ? { user_id: userId } : {}),
    ...(toolName ? { tool_name: toolName } : {}),
    ...(approvalSource ? { approval_source: approvalSource } : {}),
    ...(datetimeLocalToIso(createdFrom)
      ? { created_from: datetimeLocalToIso(createdFrom) }
      : {}),
    ...(datetimeLocalToIso(createdTo)
      ? { created_to: datetimeLocalToIso(createdTo) }
      : {}),
    limit: pageSize,
    offset: requestedOffset,
  }

  const toolAuditQuery = useQuery({
    queryKey: queryKeys.toolAudit(params),
    queryFn: () => listToolAudit(params),
    placeholderData: keepPreviousData,
  })

  const total = toolAuditQuery.data?.total ?? 0

  const correctPage = useCallback(
    (nextPage: number) => {
      void navigate({
        search: (prev) => ({ ...prev, page: nextPage }),
        replace: true,
      })
    },
    [navigate]
  )

  const shownPage = useClampedPage({
    requestedOffset,
    pageSize,
    total,
    settled: Boolean(toolAuditQuery.data) && !toolAuditQuery.isPlaceholderData,
    onCorrectedPage: correctPage,
  })

  const applyFilter = useCallback(
    (patch: Partial<typeof search>) => {
      void navigate({
        search: (prev) => ({ ...prev, ...patch, page: 1 }),
        replace: true,
      })
    },
    [navigate]
  )

  const changePage = useCallback(
    (next: number) => {
      void navigate({
        search: (prev) => ({ ...prev, page: Math.max(1, next) }),
      })
    },
    [navigate]
  )

  const changePageSize = useCallback(
    (next: number) => {
      void navigate({
        search: (prev) => ({ ...prev, pageSize: next, page: 1 }),
      })
    },
    [navigate]
  )

  const resetFilters = useCallback(() => {
    void navigate({
      search: (prev) => ({
        ...prev,
        userId: '',
        toolName: '',
        approvalSource: '',
        createdFrom: '',
        createdTo: '',
        page: 1,
      }),
      replace: true,
    })
  }, [navigate])

  const rows = useMemo(
    () => toolAuditQuery.data?.items ?? [],
    [toolAuditQuery.data]
  )

  const hasFilters =
    userId !== '' ||
    toolName !== '' ||
    approvalSource !== '' ||
    createdFrom !== '' ||
    createdTo !== ''
  const emptyText = hasFilters
    ? '没有匹配当前筛选条件的工具审计记录'
    : '暂无审计记录'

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
            <h2 className='text-2xl font-bold tracking-tight'>工具审计</h2>
            <p className='text-muted-foreground'>
              每次工具调用的审批来源、执行结果与耗时。参数只显示哈希前 8
              位与键名（后端不存参数值）；
              被拒绝、暂缓的调用没有执行过，故没有耗时。
            </p>
          </div>
        </div>

        <ToolAuditToolbar
          userId={userId}
          toolName={toolName}
          approvalSource={approvalSource}
          createdFrom={createdFrom}
          createdTo={createdTo}
          onUserIdChange={(value) => applyFilter({ userId: value })}
          onToolNameChange={(value) => applyFilter({ toolName: value })}
          onApprovalSourceChange={(value) =>
            applyFilter({ approvalSource: value })
          }
          onCreatedFromChange={(value) => applyFilter({ createdFrom: value })}
          onCreatedToChange={(value) => applyFilter({ createdTo: value })}
          onReset={resetFilters}
        />

        {toolAuditQuery.isError ? (
          <Alert variant='destructive'>
            <AlertTriangle />
            <AlertTitle>工具审计加载失败</AlertTitle>
            <AlertDescription className='flex flex-wrap items-center gap-2'>
              {describeFailure(toolAuditQuery.error)}
              <Button
                variant='outline'
                size='sm'
                onClick={() => void toolAuditQuery.refetch()}
              >
                重试
              </Button>
            </AlertDescription>
          </Alert>
        ) : null}

        <ToolAuditTable
          rows={rows}
          loading={toolAuditQuery.isPending}
          fetching={toolAuditQuery.isFetching}
          emptyText={emptyText}
          hasFilters={hasFilters}
          onClearFilters={resetFilters}
        />

        <AuditPagination
          page={shownPage}
          pageSize={pageSize}
          total={total}
          disabled={toolAuditQuery.isFetching}
          onPageChange={changePage}
          onPageSizeChange={changePageSize}
        />
      </Main>
    </>
  )
}
