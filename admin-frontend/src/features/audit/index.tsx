import { useCallback, useMemo } from 'react'
import { keepPreviousData, useQuery } from '@tanstack/react-query'
import { getRouteApi } from '@tanstack/react-router'
import { AlertTriangle } from 'lucide-react'
import {
  describeFailure,
  listAdminAudit,
  type AdminAuditParams,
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
import { AdminAuditTable } from './components/admin-audit-table'
import { AdminAuditToolbar } from './components/admin-audit-toolbar'
import { AuditPagination } from './components/audit-pagination'
import { datetimeLocalToIso } from './lib/audit-format'
import { useClampedPage } from './lib/use-clamped-page'

const auditRoute = getRouteApi('/_authenticated/audit')

/**
 * 管理动作审计（只读）：成功的管理写操作流水，筛选/翻页走 URL（与用户页同一套状态模型：
 * 刷新、前进后退、分享链接都能回到同屏；`offset = (page - 1) * pageSize`）。
 *
 * 只读：本页没有任何删除/导出入口——审计行是追责证据，页面上可点的动作越少越好。
 * 全站守卫在 `_authenticated` 路由层（登录 + admin），本页不另加权限门槛，
 * 与后端 `GET /api/admin/audit` 的 router 级 `current_admin` 守卫同级。
 */
export function AdminAudit() {
  const search = auditRoute.useSearch()
  const navigate = auditRoute.useNavigate()

  const action = search.action ?? ''
  const targetType = search.targetType ?? ''
  const start = search.start ?? ''
  const end = search.end ?? ''
  const page = search.page ?? 1
  const pageSize = search.pageSize ?? DEFAULT_PAGE_SIZE

  const requestedOffset = (page - 1) * pageSize
  const params: AdminAuditParams = {
    ...(action ? { action } : {}),
    ...(targetType ? { target_type: targetType } : {}),
    ...(datetimeLocalToIso(start) ? { start: datetimeLocalToIso(start) } : {}),
    ...(datetimeLocalToIso(end) ? { end: datetimeLocalToIso(end) } : {}),
    limit: pageSize,
    offset: requestedOffset,
  }

  const auditQuery = useQuery({
    queryKey: queryKeys.adminAudit(params),
    queryFn: () => listAdminAudit(params),
    // 翻页/改筛选时保留上一屏的行：否则每换一次 key 都会闪一下空表
    placeholderData: keepPreviousData,
  })

  const total = auditQuery.data?.total ?? 0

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
    settled: Boolean(auditQuery.data) && !auditQuery.isPlaceholderData,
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
    // 只清筛选与页码，`pageSize` 保留：管理员选了每页条数，重置不该把它改回默认。
    void navigate({
      search: (prev) => ({
        ...prev,
        action: '',
        targetType: '',
        start: '',
        end: '',
        page: 1,
      }),
      replace: true,
    })
  }, [navigate])

  const rows = useMemo(() => auditQuery.data?.items ?? [], [auditQuery.data])

  const hasFilters =
    action !== '' || targetType !== '' || start !== '' || end !== ''
  const emptyText = hasFilters
    ? '没有匹配当前筛选条件的管理审计记录'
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
            <h2 className='text-2xl font-bold tracking-tight'>管理审计</h2>
            <p className='text-muted-foreground'>
              成功的管理写操作流水：提供商与模型变更、用户封禁/解封与角色调整、系统配置修改。
              「变更字段」只含字段名，不含变更值；操作者为空表示系统/脚本的无身份写入。
            </p>
          </div>
        </div>

        <AdminAuditToolbar
          action={action}
          targetType={targetType}
          start={start}
          end={end}
          onActionChange={(value) => applyFilter({ action: value })}
          onTargetTypeChange={(value) => applyFilter({ targetType: value })}
          onStartChange={(value) => applyFilter({ start: value })}
          onEndChange={(value) => applyFilter({ end: value })}
          onReset={resetFilters}
        />

        {auditQuery.isError ? (
          <Alert variant='destructive'>
            <AlertTriangle />
            <AlertTitle>管理审计加载失败</AlertTitle>
            <AlertDescription className='flex flex-wrap items-center gap-2'>
              {describeFailure(auditQuery.error)}
              <Button
                variant='outline'
                size='sm'
                onClick={() => void auditQuery.refetch()}
              >
                重试
              </Button>
            </AlertDescription>
          </Alert>
        ) : null}

        <AdminAuditTable
          rows={rows}
          loading={auditQuery.isPending}
          fetching={auditQuery.isFetching}
          emptyText={emptyText}
          hasFilters={hasFilters}
          onClearFilters={resetFilters}
        />

        <AuditPagination
          page={shownPage}
          pageSize={pageSize}
          total={total}
          disabled={auditQuery.isFetching}
          onPageChange={changePage}
          onPageSizeChange={changePageSize}
        />
      </Main>
    </>
  )
}
