import { useCallback, useEffect, useMemo, useState } from 'react'
import {
  keepPreviousData,
  useMutation,
  useQuery,
  useQueryClient,
} from '@tanstack/react-query'
import { getRouteApi } from '@tanstack/react-router'
import { type RowSelectionState } from '@tanstack/react-table'
import { AlertTriangle, Copy, Loader2, Plus } from 'lucide-react'
import { toast } from 'sonner'
import {
  ROLE_LABELS,
  banUser,
  clampUsersOffset,
  deleteUser,
  describeFailure,
  issuePasswordResetLink,
  listUsers,
  setUserRole,
  unbanUser,
  type AdminUser,
  type SettableRole,
  type UserStatusFilter,
} from '@/lib/admin'
import { isSuperadmin } from '@/lib/auth'
import { queryKeys } from '@/lib/query-keys'
import { Alert, AlertDescription, AlertTitle } from '@/components/ui/alert'
import { Button } from '@/components/ui/button'
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from '@/components/ui/dialog'
import { Input } from '@/components/ui/input'
import { Label } from '@/components/ui/label'
import { ConfirmDialog } from '@/components/confirm-dialog'
import { Header } from '@/components/layout/header'
import { Main } from '@/components/layout/main'
import { ProfileDropdown } from '@/components/profile-dropdown'
import { Search } from '@/components/search'
import { ThemeSwitch } from '@/components/theme-switch'
import { CreateUserDialog } from './components/create-user-dialog'
import { UsersPagination } from './components/users-pagination'
import { UsersTable } from './components/users-table'
import { UsersToolbar } from './components/users-toolbar'
import { DEFAULT_PAGE_SIZE, pageCountOf } from './lib/pagination'
import { creatableRoles } from './lib/user-rules'

const authenticatedRoute = getRouteApi('/_authenticated')
const usersRoute = getRouteApi('/_authenticated/users/')

/**
 * 用户列表的查询前缀：`queryKeys.users(params)` 是它的子键，所以任何一次写操作
 * 失效这个前缀，等于让所有「筛选 + 页码」组合的缓存一起重取。
 */
const USERS_QUERY_PREFIX = ['admin', 'users'] as const

/** 一次用户写操作的三种形状：封禁、解封、改角色。 */
type UserMutationInput =
  | { kind: 'ban'; user: AdminUser }
  | { kind: 'unban'; user: AdminUser }
  | { kind: 'role'; user: AdminUser; role: SettableRole }

/**
 * 用户管理。
 *
 * ## 状态都在 URL 里
 *
 * 搜索词、状态筛选、页码、每页条数都走路由搜索参数：刷新、分享链接、浏览器前进后退
 * 都能回到同一屏。`offset = (page - 1) * pageSize`，翻页 = 换 query key。
 *
 * ## 越界纠正
 *
 * 封掉最后一页的最后一个人时总数会变小，原 offset 就落到一个空页上——用
 * `clampUsersOffset` 夹回仍然存在的最后一页，再把结果写回 URL。只夹渲染是不够的：
 * 那样地址栏与请求参数会长期指着不存在的页，刷新一次又回到空页。
 *
 * ## 批量动作
 *
 * 逐个串行提交而不是新增批量接口：后端每个封禁都要做等级校验与会话清理，单个失败
 * 不该让整批回滚（「A 已封、B 权限不够」比「整批失败」更接近管理员的本意）。
 */
export function Accounts() {
  const { user } = authenticatedRoute.useRouteContext()
  const search = usersRoute.useSearch()
  const navigate = usersRoute.useNavigate()
  const queryClient = useQueryClient()

  const canManageRoles = isSuperadmin(user)
  const currentUserEmail = user?.email ?? null

  const query = search.query ?? ''
  const status: UserStatusFilter = search.status ?? 'all'
  const page = search.page ?? 1
  const pageSize = search.pageSize ?? DEFAULT_PAGE_SIZE

  const [rowSelection, setRowSelection] = useState<RowSelectionState>({})
  const [pendingBan, setPendingBan] = useState<AdminUser | null>(null)
  const [pendingUnban, setPendingUnban] = useState<AdminUser | null>(null)
  const [pendingRole, setPendingRole] = useState<{
    user: AdminUser
    role: SettableRole
  } | null>(null)
  const [pendingBulk, setPendingBulk] = useState<{
    action: 'ban' | 'unban'
    users: AdminUser[]
  } | null>(null)
  const [createOpen, setCreateOpen] = useState(false)
  const [pendingDelete, setPendingDelete] = useState<AdminUser | null>(null)
  const [deleting, setDeleting] = useState(false)
  const [issuingReset, setIssuingReset] = useState(false)
  // 一次性令牌只活在这个 state 里（对话框关掉即丢，页面不持久化）：它等价于改密凭据，进任何存储都是多一份泄露面。
  const [resetLinkResult, setResetLinkResult] = useState<{
    email: string
    token: string
    expiresIn: number
  } | null>(null)

  const requestedOffset = (page - 1) * pageSize
  const params = { query, status, limit: pageSize, offset: requestedOffset }

  const usersQuery = useQuery({
    queryKey: queryKeys.users(params),
    queryFn: () => listUsers(params),
    // 翻页/改筛选时保留上一屏的行：否则每换一次 key 都会闪一下空表
    placeholderData: keepPreviousData,
  })

  const total = usersQuery.data?.total ?? 0
  const pageCount = pageCountOf(total, pageSize)

  /**
   * 越界纠正用的 offset。
   *
   * 只在**当前这组参数真正返回过数据**时才夹：`keepPreviousData` 期间 `data` 是上一页
   * 的结果，用它判断会把「刚翻到第 2 页」误判成越界，把用户弹回第 1 页。
   */
  const clampedOffset =
    usersQuery.data && !usersQuery.isPlaceholderData
      ? clampUsersOffset(requestedOffset, pageSize, usersQuery.data.total)
      : requestedOffset
  const shownPage = Math.floor(clampedOffset / pageSize) + 1

  useEffect(() => {
    if (!usersQuery.data || usersQuery.isPlaceholderData) return
    if (clampedOffset === requestedOffset) return
    void navigate({
      search: (prev) => ({ ...prev, page: shownPage }),
      replace: true,
    })
  }, [
    clampedOffset,
    navigate,
    requestedOffset,
    shownPage,
    usersQuery.data,
    usersQuery.isPlaceholderData,
  ])

  // 只取稳定的 `mutateAsync` 与 `isPending`：整个 mutation 对象每次渲染都是新引用，
  // 直接进 useCallback 的依赖数组会让下面每个回调逐帧重建（@tanstack/query/no-unstable-deps）。
  const { mutateAsync: runMutation, isPending: isMutating } = useMutation({
    mutationFn: async (input: UserMutationInput) => {
      if (input.kind === 'ban') return banUser(input.user.id)
      if (input.kind === 'unban') return unbanUser(input.user.id)
      return setUserRole(input.user.id, input.role)
    },
    onSuccess: () => {
      void queryClient.invalidateQueries({ queryKey: USERS_QUERY_PREFIX })
    },
  })

  const handleBan = useCallback(
    async (target: AdminUser) => {
      setPendingBan(null)
      try {
        await runMutation({ kind: 'ban', user: target })
        toast.success(`已封禁 ${target.email}，该用户的所有会话已失效`)
      } catch (error) {
        toast.error(describeFailure(error))
      }
    },
    [runMutation]
  )

  const handleUnban = useCallback(
    async (target: AdminUser) => {
      setPendingUnban(null)
      try {
        await runMutation({ kind: 'unban', user: target })
        toast.success(`已解封 ${target.email}`)
      } catch (error) {
        toast.error(describeFailure(error))
      }
    },
    [runMutation]
  )

  const handleSetRole = useCallback(
    async (target: AdminUser, role: SettableRole) => {
      setPendingRole(null)
      try {
        await runMutation({ kind: 'role', user: target, role })
        toast.success(
          `${target.email} 已设为${ROLE_LABELS[role]}，需重新登录生效`
        )
      } catch (error) {
        toast.error(describeFailure(error))
      }
    },
    [runMutation]
  )

  const handleDelete = useCallback(
    async (target: AdminUser) => {
      setPendingDelete(null)
      setDeleting(true)
      try {
        await deleteUser(target.id)
        toast.success(`已删除 ${target.email}，其全部数据已级联清除`)
        void queryClient.invalidateQueries({ queryKey: USERS_QUERY_PREFIX })
      } catch (error) {
        toast.error(describeFailure(error))
      } finally {
        setDeleting(false)
      }
    },
    [queryClient]
  )

  const handleResetLink = useCallback(async (target: AdminUser) => {
    setIssuingReset(true)
    try {
      const link = await issuePasswordResetLink(target.id)
      setResetLinkResult({
        email: target.email,
        token: link.reset_token,
        expiresIn: link.expires_in,
      })
    } catch (error) {
      toast.error(describeFailure(error))
    } finally {
      setIssuingReset(false)
    }
  }, [])

  const handleCreated = useCallback(
    (created: AdminUser) => {
      void queryClient.invalidateQueries({ queryKey: USERS_QUERY_PREFIX })
      toast.success(
        `已创建 ${created.email}（${ROLE_LABELS[created.role] ?? created.role}）`
      )
    },
    [queryClient]
  )

  const copyResetToken = useCallback(async () => {
    if (!resetLinkResult) return
    try {
      await navigator.clipboard.writeText(resetLinkResult.token)
      toast.success('重置令牌已复制，请通过安全渠道交给用户')
    } catch {
      toast.error('复制失败，请手动选中文本复制')
    }
  }, [resetLinkResult])

  /**
   * 批量封禁 / 解封：串行逐个提交，失败不中断。
   *
   * 顺序执行而不是 `Promise.all`：这批动作会各自删会话、回收沙箱，并发打过去既没有
   * 收益（人是逐个看的）又让失败归属变模糊。
   */
  const handleBulk = useCallback(
    async (action: 'ban' | 'unban', targets: AdminUser[]) => {
      setPendingBulk(null)
      let ok = 0
      const failures: string[] = []

      for (const target of targets) {
        try {
          await runMutation({ kind: action, user: target })
          ok += 1
        } catch (error) {
          failures.push(`${target.email}：${describeFailure(error)}`)
        }
      }

      const verb = action === 'ban' ? '封禁' : '解封'
      if (failures.length === 0) {
        toast.success(`已${verb} ${ok} 个账号`)
      } else if (ok === 0) {
        toast.error(
          `${verb}失败：${failures[0]}${failures.length > 1 ? `（共 ${failures.length} 个失败）` : ''}`
        )
      } else {
        toast.error(
          `已${verb} ${ok} 个，${failures.length} 个失败：${failures[0]}`
        )
      }
      setRowSelection({})
    },
    [runMutation]
  )

  const changeQuery = useCallback(
    (next: string) => {
      setRowSelection({})
      void navigate({
        search: (prev) => ({ ...prev, query: next, page: 1 }),
        replace: true,
      })
    },
    [navigate]
  )

  const changeStatus = useCallback(
    (next: UserStatusFilter) => {
      setRowSelection({})
      void navigate({ search: (prev) => ({ ...prev, status: next, page: 1 }) })
    },
    [navigate]
  )

  const changePage = useCallback(
    (next: number) => {
      setRowSelection({})
      void navigate({
        search: (prev) => ({ ...prev, page: Math.max(1, next) }),
      })
    },
    [navigate]
  )

  const changePageSize = useCallback(
    (next: number) => {
      setRowSelection({})
      void navigate({
        search: (prev) => ({ ...prev, pageSize: next, page: 1 }),
      })
    },
    [navigate]
  )

  const resetFilters = useCallback(() => {
    setRowSelection({})
    // 只清筛选与页码，`pageSize` 保留：管理员选了每页 50 条，重置筛选不该把它改回 20
    void navigate({
      search: (prev) => ({ ...prev, query: '', status: 'all', page: 1 }),
      replace: true,
    })
  }, [navigate])

  const requestResetLink = useCallback(
    (target: AdminUser) => {
      void handleResetLink(target)
    },
    [handleResetLink]
  )
  const createRoles = creatableRoles(user?.role)
  const requestUnban = useCallback(
    (target: AdminUser) => setPendingUnban(target),
    []
  )
  const requestRole = useCallback(
    (target: AdminUser, role: SettableRole) =>
      setPendingRole({ user: target, role }),
    []
  )
  const requestBulkBan = useCallback(
    (targets: AdminUser[]) => setPendingBulk({ action: 'ban', users: targets }),
    []
  )
  const requestBulkUnban = useCallback(
    (targets: AdminUser[]) =>
      setPendingBulk({ action: 'unban', users: targets }),
    []
  )

  const users = useMemo(() => usersQuery.data?.items ?? [], [usersQuery.data])

  const hasFilters = query !== '' || status !== 'all'
  const emptyText = query
    ? `没有匹配「${query}」的用户`
    : status === 'banned'
      ? '没有被封禁的账号'
      : status === 'active'
        ? '没有正常状态的账号'
        : '还没有任何用户'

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
            <h2 className='text-2xl font-bold tracking-tight'>用户管理</h2>
            <p className='text-muted-foreground'>
              按邮箱检索账号。封禁会立即断开该用户的所有会话，解封只恢复登录能力（不恢复旧会话）。
              {canManageRoles
                ? '修改角色同样立即生效，对方需重新登录。'
                : '角色设置仅超级管理员可用。'}
            </p>
          </div>
          {canManageRoles ? (
            <Button onClick={() => setCreateOpen(true)} className='gap-1.5'>
              <Plus className='size-4' aria-hidden='true' />
              新建用户
            </Button>
          ) : null}
        </div>

        <UsersToolbar
          query={query}
          status={status}
          fetching={usersQuery.isFetching}
          onQueryChange={changeQuery}
          onStatusChange={changeStatus}
          onReset={resetFilters}
        />

        {usersQuery.isError ? (
          <Alert variant='destructive'>
            <AlertTriangle />
            <AlertTitle>用户列表加载失败</AlertTitle>
            <AlertDescription className='flex flex-wrap items-center gap-2'>
              {describeFailure(usersQuery.error)}
              <Button
                variant='outline'
                size='sm'
                onClick={() => void usersQuery.refetch()}
              >
                重试
              </Button>
            </AlertDescription>
          </Alert>
        ) : null}

        <UsersTable
          users={users}
          loading={usersQuery.isPending}
          fetching={usersQuery.isFetching}
          pageCount={pageCount}
          emptyText={emptyText}
          hasFilters={hasFilters}
          onClearFilters={resetFilters}
          rowSelection={rowSelection}
          onRowSelectionChange={setRowSelection}
          currentUserEmail={currentUserEmail}
          canManageRoles={canManageRoles}
          busy={isMutating || deleting || issuingReset}
          onBan={setPendingBan}
          onUnban={requestUnban}
          onDelete={setPendingDelete}
          onResetLink={requestResetLink}
          onRoleChange={requestRole}
          onBulkBan={requestBulkBan}
          onBulkUnban={requestBulkUnban}
        />

        <UsersPagination
          page={shownPage}
          pageSize={pageSize}
          total={total}
          disabled={usersQuery.isFetching}
          onPageChange={changePage}
          onPageSizeChange={changePageSize}
        />

        <ConfirmDialog
          open={pendingBan !== null}
          onOpenChange={(open) => {
            if (!open) setPendingBan(null)
          }}
          title='封禁用户'
          desc={
            pendingBan
              ? `封禁后 ${pendingBan.email} 将立即被踢下线，且无法重新登录；解封后可恢复登录。`
              : ''
          }
          confirmText='封禁'
          cancelBtnText='取消'
          destructive
          isLoading={isMutating}
          handleConfirm={() => {
            if (pendingBan) void handleBan(pendingBan)
          }}
        />

        <ConfirmDialog
          open={pendingUnban !== null}
          onOpenChange={(open) => {
            if (!open) setPendingUnban(null)
          }}
          title='解封用户'
          desc={
            pendingUnban
              ? `解封后 ${pendingUnban.email} 可以重新登录；旧会话不会恢复，对方需要重新登录。`
              : ''
          }
          confirmText='解封'
          cancelBtnText='取消'
          isLoading={isMutating}
          handleConfirm={() => {
            if (pendingUnban) void handleUnban(pendingUnban)
          }}
        />

        <ConfirmDialog
          open={pendingRole !== null}
          onOpenChange={(open) => {
            if (!open) setPendingRole(null)
          }}
          title={pendingRole?.role === 'admin' ? '设为管理员' : '取消管理员'}
          desc={
            pendingRole
              ? pendingRole.role === 'admin'
                ? `${pendingRole.user.email} 将能进入管理后台、维护模型提供商与封禁普通用户。该用户当前的登录会话会立即失效，需要重新登录。`
                : `${pendingRole.user.email} 将失去管理后台的全部权限，当前会话会立即失效，需要重新登录。`
              : ''
          }
          confirmText={
            pendingRole?.role === 'admin' ? '设为管理员' : '取消管理员'
          }
          cancelBtnText='取消'
          destructive={pendingRole?.role === 'user'}
          isLoading={isMutating}
          handleConfirm={() => {
            if (pendingRole)
              void handleSetRole(pendingRole.user, pendingRole.role)
          }}
        />

        <ConfirmDialog
          open={pendingBulk !== null}
          onOpenChange={(open) => {
            if (!open) setPendingBulk(null)
          }}
          title={pendingBulk?.action === 'ban' ? '批量封禁' : '批量解封'}
          desc={
            pendingBulk
              ? pendingBulk.action === 'ban'
                ? `将封禁 ${pendingBulk.users.length} 个账号，它们的会话会立即失效。失败的会单独提示，不影响其他账号。`
                : `将解封 ${pendingBulk.users.length} 个账号，恢复登录能力（旧会话不恢复）。`
              : ''
          }
          confirmText={pendingBulk?.action === 'ban' ? '全部封禁' : '全部解封'}
          cancelBtnText='取消'
          destructive={pendingBulk?.action === 'ban'}
          disabled={(pendingBulk?.users.length ?? 0) === 0}
          isLoading={isMutating}
          handleConfirm={() => {
            if (pendingBulk)
              void handleBulk(pendingBulk.action, pendingBulk.users)
          }}
        />

        <ConfirmDialog
          open={pendingDelete !== null}
          onOpenChange={(open) => {
            if (!open) setPendingDelete(null)
          }}
          title='删除用户'
          desc={
            pendingDelete
              ? `将永久删除 ${pendingDelete.email} 及其全部数据：会话、同步记录、对话与消息、附件、用量记录、工具审计与执行环境租约都会级联清除；附件对象将尽力删除，沙箱产物留待存储桶生命周期清理。此操作不可恢复。`
              : ''
          }
          confirmText='确认删除'
          cancelBtnText='取消'
          destructive
          isLoading={deleting}
          handleConfirm={() => {
            if (pendingDelete) void handleDelete(pendingDelete)
          }}
        />

        <Dialog
          open={resetLinkResult !== null}
          onOpenChange={(open) => {
            if (!open) setResetLinkResult(null)
          }}
        >
          <DialogContent className='sm:max-w-md'>
            <DialogHeader>
              <DialogTitle>密码重置链接</DialogTitle>
              <DialogDescription>
                已为 {resetLinkResult?.email ?? ''}{' '}
                签发一次性重置令牌。请复制后通过安全渠道交给用户本人——令牌只显示这一次，关掉对话框后无法再查看，过期后需重新签发。
              </DialogDescription>
            </DialogHeader>
            {resetLinkResult ? (
              <>
                <div className='flex flex-col gap-1.5'>
                  <Label htmlFor='reset-link-token'>重置令牌</Label>
                  <div className='flex gap-2'>
                    <Input
                      id='reset-link-token'
                      readOnly
                      value={resetLinkResult.token}
                      onFocus={(event) => event.target.select()}
                      aria-label='重置令牌'
                      className='font-mono text-xs'
                    />
                    <Button
                      type='button'
                      variant='outline'
                      onClick={() => void copyResetToken()}
                      className='shrink-0 gap-1.5'
                    >
                      <Copy className='size-3.5' aria-hidden='true' />
                      复制
                    </Button>
                  </div>
                  <p className='text-xs text-muted-foreground'>
                    有效期约{' '}
                    {Math.max(1, Math.round(resetLinkResult.expiresIn / 60))}{' '}
                    分钟，请尽快转交；
                    用户端改密入口接入后，用户可在那里使用该令牌。
                  </p>
                </div>
                <DialogFooter>
                  <Button
                    type='button'
                    onClick={() => setResetLinkResult(null)}
                  >
                    完成
                  </Button>
                </DialogFooter>
              </>
            ) : null}
          </DialogContent>
        </Dialog>

        {canManageRoles ? (
          <CreateUserDialog
            open={createOpen}
            onOpenChange={setCreateOpen}
            roles={createRoles}
            onCreated={handleCreated}
          />
        ) : null}

        {/* 长任务的进度提示：批量串行时按钮已禁用，这里再把「正在做什么」说清楚 */}
        {isMutating || deleting || issuingReset ? (
          <p
            role='status'
            className='flex items-center gap-1.5 text-xs text-muted-foreground'
          >
            <Loader2 className='size-3 animate-spin' aria-hidden='true' />
            正在提交变更…
          </p>
        ) : null}
      </Main>
    </>
  )
}
