import { useMemo } from 'react'
import {
  flexRender,
  getCoreRowModel,
  useReactTable,
  type ColumnDef,
  type OnChangeFn,
  type RowSelectionState,
} from '@tanstack/react-table'
import {
  KeyRound,
  ShieldCheck,
  ShieldMinus,
  Trash2,
  UserX,
  X,
} from 'lucide-react'
import { ROLE_LABELS, type AdminUser, type SettableRole } from '@/lib/admin'
import { Badge } from '@/components/ui/badge'
import { Button } from '@/components/ui/button'
import { Card } from '@/components/ui/card'
import { Checkbox } from '@/components/ui/checkbox'
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from '@/components/ui/select'
import {
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableHeader,
  TableRow,
} from '@/components/ui/table'
import {
  banBlockedReason,
  canSelectUser,
  deleteBlockedReason,
  isSelf,
  resetLinkBlockedReason,
  roleChangeBlockReason,
  settledRole,
} from '../lib/user-rules'

type UsersTableProps = {
  users: AdminUser[]
  /** 首屏（还没有任何数据）——必须与「取数中但有旧数据」区分开。 */
  loading: boolean
  /** 任一请求在飞（换页、失效重取）：整表降透明度，控件禁用。 */
  fetching: boolean
  pageCount: number
  /** 空态文案由调用方按当前筛选条件决定。 */
  emptyText: string
  hasFilters: boolean
  onClearFilters: () => void
  rowSelection: RowSelectionState
  onRowSelectionChange: OnChangeFn<RowSelectionState>
  currentUserEmail: string | null
  canManageRoles: boolean
  /** 有写操作在提交：所有行按钮禁用，避免并发点出两个相反的动作。 */
  busy: boolean
  onBan: (user: AdminUser) => void
  onUnban: (user: AdminUser) => void
  onDelete: (user: AdminUser) => void
  onResetLink: (user: AdminUser) => void
  onRoleChange: (user: AdminUser, role: SettableRole) => void
  onBulkBan: (users: AdminUser[]) => void
  onBulkUnban: (users: AdminUser[]) => void
}

/**
 * 用户表格。
 *
 * TanStack Table 只负责**表格状态**（多选、半选、行模型），分页交给 URL：
 * `manualPagination` + 后端 `total` 推导的 `pageCount`，不做前端切片——用户量上万时
 * 一次拉全量再切页是不可行的。
 */
export function UsersTable({
  users,
  loading,
  fetching,
  pageCount,
  emptyText,
  hasFilters,
  onClearFilters,
  rowSelection,
  onRowSelectionChange,
  currentUserEmail,
  canManageRoles,
  busy,
  onBan,
  onUnban,
  onDelete,
  onResetLink,
  onRoleChange,
  onBulkBan,
  onBulkUnban,
}: UsersTableProps) {
  const selectedUsers = useMemo(
    () => users.filter((user) => rowSelection[user.id]),
    [users, rowSelection]
  )

  // 批量封禁只对正常账号有意义，批量解封只对已封禁账号有意义；跳过的数量要说出来。
  const banTargets = useMemo(
    () => selectedUsers.filter((user) => user.is_active),
    [selectedUsers]
  )
  const unbanTargets = useMemo(
    () => selectedUsers.filter((user) => !user.is_active),
    [selectedUsers]
  )
  const skippedForBan = selectedUsers.length - banTargets.length
  const skippedForUnban = selectedUsers.length - unbanTargets.length

  const columns = useMemo<ColumnDef<AdminUser>[]>(
    () => [
      {
        id: 'select',
        header: ({ table }) => (
          <Checkbox
            aria-label='全选本页用户'
            checked={
              table.getIsAllPageRowsSelected()
                ? true
                : table.getIsSomePageRowsSelected()
                  ? 'indeterminate'
                  : false
            }
            onCheckedChange={(checked) =>
              table.toggleAllPageRowsSelected(checked === true)
            }
          />
        ),
        cell: ({ row }) => {
          const user = row.original
          const reason = isSelf(user, currentUserEmail)
            ? '不能选择当前登录的账号'
            : canSelectUser(user, currentUserEmail, canManageRoles)
              ? null
              : '该账号不能在这里操作'
          return (
            <span title={reason ?? undefined}>
              <Checkbox
                aria-label={`选择 ${user.email}`}
                checked={row.getIsSelected()}
                disabled={reason !== null}
                onCheckedChange={(checked) =>
                  row.toggleSelected(checked === true)
                }
              />
            </span>
          )
        },
        meta: { className: 'w-10' },
        enableSorting: false,
      },
      {
        id: 'email',
        header: '邮箱',
        accessorFn: (user) => user.email,
        cell: ({ row }) => {
          const user = row.original
          return (
            <div className='min-w-0'>
              <div className='flex items-center gap-1.5'>
                <span className='truncate text-sm'>{user.email}</span>
                {isSelf(user, currentUserEmail) ? (
                  <Badge variant='secondary'>本人</Badge>
                ) : null}
              </div>
              {!user.is_verified ? (
                <div className='mt-0.5 text-xs text-muted-foreground'>
                  邮箱未验证
                </div>
              ) : null}
            </div>
          )
        },
      },
      {
        id: 'role',
        header: '角色',
        accessorFn: (user) => user.role,
        cell: ({ row }) => {
          const { role } = row.original
          if (role === 'user') {
            return (
              <span className='text-sm text-muted-foreground'>
                {ROLE_LABELS.user}
              </span>
            )
          }
          return (
            <Badge variant={role === 'superadmin' ? 'default' : 'secondary'}>
              {ROLE_LABELS[role] ?? role}
            </Badge>
          )
        },
        meta: { className: 'w-32' },
      },
      {
        id: 'status',
        header: '状态',
        accessorFn: (user) => (user.is_active ? 'active' : 'banned'),
        cell: ({ row }) => {
          const user = row.original
          return (
            <div className='flex flex-wrap items-center gap-1'>
              <Badge variant={user.is_active ? 'secondary' : 'destructive'}>
                {user.is_active ? '正常' : '已封禁'}
              </Badge>
              {user.is_verified ? (
                <Badge variant='outline'>已认证</Badge>
              ) : (
                <Badge variant='outline' className='text-muted-foreground'>
                  未认证
                </Badge>
              )}
            </div>
          )
        },
        meta: { className: 'w-44' },
      },
      {
        id: 'actions',
        header: () => <span className='block text-end'>操作</span>,
        cell: ({ row }) => {
          const user = row.original
          const banReason = banBlockedReason(
            user,
            currentUserEmail,
            canManageRoles
          )
          const deleteReason = deleteBlockedReason(
            user,
            currentUserEmail,
            canManageRoles
          )
          const resetReason = resetLinkBlockedReason(
            user,
            currentUserEmail,
            canManageRoles
          )
          const roleReason = roleChangeBlockReason(
            user,
            currentUserEmail,
            canManageRoles
          )
          const currentRole = settledRole(user.role)

          return (
            <div className='flex flex-wrap items-center justify-end gap-1.5'>
              {canManageRoles && user.role !== 'superadmin' ? (
                <span title={roleReason ?? undefined} className='inline-flex'>
                  <Select
                    value={currentRole}
                    disabled={busy || roleReason !== null}
                    onValueChange={(value) => {
                      if (value === currentRole) return
                      onRoleChange(user, value as SettableRole)
                    }}
                  >
                    <SelectTrigger
                      size='sm'
                      className='w-[7.5rem]'
                      aria-label={`修改 ${user.email} 的角色`}
                    >
                      <SelectValue />
                    </SelectTrigger>
                    <SelectContent>
                      <SelectItem value='user'>{ROLE_LABELS.user}</SelectItem>
                      <SelectItem value='admin'>{ROLE_LABELS.admin}</SelectItem>
                    </SelectContent>
                  </Select>
                </span>
              ) : null}

              <span title={banReason ?? undefined} className='inline-flex'>
                {user.is_active ? (
                  <Button
                    variant='ghost'
                    size='sm'
                    disabled={busy || banReason !== null}
                    onClick={() => onBan(user)}
                    aria-label={`封禁 ${user.email}`}
                    className='gap-1 text-destructive hover:bg-destructive/10 hover:text-destructive'
                  >
                    <UserX className='size-3.5' aria-hidden='true' />
                    封禁
                  </Button>
                ) : (
                  <Button
                    variant='outline'
                    size='sm'
                    disabled={busy || banReason !== null}
                    onClick={() => onUnban(user)}
                    aria-label={`解封 ${user.email}`}
                    className='gap-1'
                  >
                    <ShieldCheck className='size-3.5' aria-hidden='true' />
                    解封
                  </Button>
                )}
              </span>

              <span title={resetReason ?? undefined} className='inline-flex'>
                <Button
                  variant='ghost'
                  size='sm'
                  disabled={busy || resetReason !== null}
                  onClick={() => onResetLink(user)}
                  aria-label={`签发重置链接 ${user.email}`}
                  className='gap-1'
                >
                  <KeyRound className='size-3.5' aria-hidden='true' />
                  重置链接
                </Button>
              </span>

              <span title={deleteReason ?? undefined} className='inline-flex'>
                <Button
                  variant='ghost'
                  size='sm'
                  disabled={busy || deleteReason !== null}
                  onClick={() => onDelete(user)}
                  aria-label={`删除 ${user.email}`}
                  className='gap-1 text-destructive hover:bg-destructive/10 hover:text-destructive'
                >
                  <Trash2 className='size-3.5' aria-hidden='true' />
                  删除
                </Button>
              </span>

              {/* 禁用理由对读屏用户也要可见：抵在按钮上的 title 在触摸设备上摸不到 */}
              {banReason ? (
                <span className='sr-only'>（{banReason}）</span>
              ) : null}
              {resetReason ? (
                <span className='sr-only'>（{resetReason}）</span>
              ) : null}
              {deleteReason ? (
                <span className='sr-only'>（{deleteReason}）</span>
              ) : null}
            </div>
          )
        },
        meta: { className: 'w-80' },
      },
    ],
    [
      busy,
      canManageRoles,
      currentUserEmail,
      onBan,
      onDelete,
      onResetLink,
      onRoleChange,
      onUnban,
    ]
  )

  const table = useReactTable({
    data: users,
    columns,
    state: { rowSelection },
    onRowSelectionChange,
    getRowId: (user) => user.id,
    enableRowSelection: (row) =>
      canSelectUser(row.original, currentUserEmail, canManageRoles),
    getCoreRowModel: getCoreRowModel(),
    // 服务端分页：不做前端切片/排序，页码由后端 total 推导
    manualPagination: true,
    pageCount,
  })

  const columnCount = columns.length
  const rows = table.getRowModel().rows

  return (
    <Card className='gap-0 overflow-hidden py-0'>
      {/* 批量操作条：只在有选中项时出现，平时不占一行空间还不知道能干什么 */}
      {selectedUsers.length > 0 ? (
        <div className='flex flex-wrap items-center gap-2 border-b bg-primary/5 px-3 py-2 text-xs'>
          <span className='font-medium text-foreground'>
            已选 {selectedUsers.length} 个
          </span>
          <span className='text-muted-foreground'>
            （仅本页
            {skippedForBan > 0
              ? `；批量封禁跳过 ${skippedForBan} 个已封禁账号`
              : ''}
            {skippedForUnban > 0
              ? `；批量解封跳过 ${skippedForUnban} 个正常账号`
              : ''}
            ）
          </span>
          <div className='ms-auto flex items-center gap-1.5'>
            <Button
              variant='outline'
              size='sm'
              onClick={() => onBulkUnban(unbanTargets)}
              disabled={busy || unbanTargets.length === 0}
              title={
                unbanTargets.length === 0 ? '选中的账号都是正常状态' : undefined
              }
            >
              批量解封
            </Button>
            <Button
              variant='destructive'
              size='sm'
              onClick={() => onBulkBan(banTargets)}
              disabled={busy || banTargets.length === 0}
              title={
                banTargets.length === 0 ? '选中的账号都已被封禁' : undefined
              }
            >
              批量封禁
            </Button>
            <Button
              variant='ghost'
              size='sm'
              onClick={() => onRowSelectionChange({})}
              className='gap-1'
            >
              <X className='size-3.5' aria-hidden='true' />
              取消选择
            </Button>
          </div>
        </div>
      ) : null}

      <Table aria-busy={fetching}>
        <TableHeader>
          {table.getHeaderGroups().map((headerGroup) => (
            <TableRow key={headerGroup.id}>
              {headerGroup.headers.map((header) => (
                <TableHead
                  key={header.id}
                  className={header.column.columnDef.meta?.className}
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
        <TableBody
          className={
            fetching && !loading
              ? 'opacity-60 transition-opacity'
              : 'transition-opacity'
          }
        >
          {loading ? (
            <TableRow>
              <TableCell
                colSpan={columnCount}
                className='h-24 text-center text-muted-foreground'
              >
                正在加载用户…
              </TableCell>
            </TableRow>
          ) : rows.length === 0 ? (
            <TableRow>
              <TableCell
                colSpan={columnCount}
                className='h-24 text-center text-muted-foreground'
              >
                <div className='flex flex-col items-center gap-2'>
                  <span>{emptyText}</span>
                  {hasFilters ? (
                    <Button
                      variant='outline'
                      size='sm'
                      onClick={onClearFilters}
                    >
                      清除筛选
                    </Button>
                  ) : null}
                </div>
              </TableCell>
            </TableRow>
          ) : (
            rows.map((row) => (
              <TableRow
                key={row.id}
                data-state={row.getIsSelected() ? 'selected' : undefined}
              >
                {row.getVisibleCells().map((cell) => (
                  <TableCell
                    key={cell.id}
                    className={cell.column.columnDef.meta?.className}
                  >
                    {flexRender(cell.column.columnDef.cell, cell.getContext())}
                  </TableCell>
                ))}
              </TableRow>
            ))
          )}
        </TableBody>
      </Table>

      {/* 勾选只发生在列表里，读屏用户需要一个明确的状态播报 */}
      <p className='sr-only' role='status'>
        {selectedUsers.length > 0
          ? `已选择 ${selectedUsers.length} 个用户`
          : '未选择任何用户'}
      </p>

      <p className='flex items-center gap-1.5 border-t px-3 py-2 text-xs text-muted-foreground'>
        <ShieldMinus className='size-3.5' aria-hidden='true' />
        封禁/解封/删除/重置链接不允许跨越等级：管理员只能管理普通用户，超级管理员只能经运维通道调整。删除会级联清除该用户全部数据，不可恢复。
      </p>
    </Card>
  )
}
