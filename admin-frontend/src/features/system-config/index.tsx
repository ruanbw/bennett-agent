import { useCallback, useState } from 'react'
import { useQuery, useQueryClient } from '@tanstack/react-query'
import { getRouteApi, Link, useRouteContext } from '@tanstack/react-router'
import { AlertTriangle, Inbox } from 'lucide-react'
import { toast } from 'sonner'
import {
  describeFailure,
  fetchSystemConfig,
  resetSystemConfig,
  updateSystemConfig,
  type AdminSystemConfigCatalog,
  type AdminSystemConfigItem,
} from '@/lib/admin'
import { queryKeys } from '@/lib/query-keys'
import { Alert, AlertDescription } from '@/components/ui/alert'
import { Button } from '@/components/ui/button'
import {
  Card,
  CardContent,
  CardDescription,
  CardHeader,
  CardTitle,
} from '@/components/ui/card'
import { Skeleton } from '@/components/ui/skeleton'
import { Header } from '@/components/layout/header'
import { Main } from '@/components/layout/main'
import { ProfileDropdown } from '@/components/profile-dropdown'
import { Search } from '@/components/search'
import { ThemeSwitch } from '@/components/theme-switch'
import { ConfigItemCard } from './components/config-item-card'
import {
  canEditSystemConfigGroup,
  canEditSystemConfigItem,
  findSystemConfigGroup,
  replaceSystemConfigItem,
} from './lib/catalog'

const systemConfigRoute = getRouteApi('/_authenticated/system-config/$group')

/**
 * 系统配置。
 *
 * ## 一份目录，六个分组
 *
 * 分组与配置项全部由 `GET /api/admin/system-config` 给出，页面只负责按地址里的 `group`
 * 选一组渲染。不在前端写死字段清单：配置项会随部署版本增减，写死一份就等于每个版本都
 * 要在两处同步维护，漏一处就是「菜单里有、页面上没有」。
 *
 * ## 写入后不整页重取
 *
 * `PUT` 会返回改完的 item，直接替换缓存里那一项（`replaceSystemConfigItem`），页面不会
 * 闪一次 loading，其它五组的缓存也不会被顺手判失效。只有「恢复默认」例外：`DELETE` 返回
 * 204、没有新的 item，只能重取一次目录。
 *
 * ## 分组不存在要有话说
 *
 * 地址里的分组名可能来自旧书签或手输。这时给出「这个分组不存在」并列出后端实际返回的
 * 分组，而不是渲染一张空卡片——空卡片会被读成「这一组本来就没有配置项」。
 */
export function SystemConfig() {
  const { group: groupKey } = systemConfigRoute.useParams()
  const { user } = useRouteContext({ from: '/_authenticated' })
  const readOnly = !canEditSystemConfigGroup(groupKey, user.role)
  const queryClient = useQueryClient()
  /** 同一时间只允许一个配置项落库；值是 key，用来只禁用正在写的那一行。 */
  const [busyKey, setBusyKey] = useState<string | null>(null)

  const catalogQuery = useQuery({
    queryKey: queryKeys.systemConfig,
    queryFn: fetchSystemConfig,
  })

  const catalog = catalogQuery.data
  const group = catalog ? findSystemConfigGroup(catalog, groupKey) : undefined

  const saveConfig = useCallback(
    async (item: AdminSystemConfigItem, value: string | number | boolean) => {
      setBusyKey(item.key)
      try {
        const updated = await updateSystemConfig(item.key, value)
        queryClient.setQueryData<AdminSystemConfigCatalog>(
          queryKeys.systemConfig,
          (previous) =>
            previous ? replaceSystemConfigItem(previous, updated) : previous
        )
        toast.success(`「${item.label}」已保存`)
        return true
      } catch (error) {
        // 后端 detail 优先（例如「该值不满足约束」）：比「操作失败」更能让管理员知道改什么
        toast.error(describeFailure(error))
        return false
      } finally {
        setBusyKey(null)
      }
    },
    [queryClient]
  )

  const resetConfig = useCallback(
    async (item: AdminSystemConfigItem) => {
      setBusyKey(item.key)
      try {
        await resetSystemConfig(item.key)
        // 204 没有返回体，拿不到「恢复成了什么」，只能重取目录。重取期间 react-query 保留
        // 旧数据，页面不会空一下，也不会把草稿冲掉（这一行随后按新 item 重挂载）。
        await queryClient.invalidateQueries({
          queryKey: queryKeys.systemConfig,
        })
        toast.success(`「${item.label}」已恢复默认值`)
        return true
      } catch (error) {
        toast.error(describeFailure(error))
        return false
      } finally {
        setBusyKey(null)
      }
    },
    [queryClient]
  )

  return (
    <>
      <Header fixed>
        <Search className='me-auto' />
        <ThemeSwitch />
        <ProfileDropdown />
      </Header>

      <Main className='flex flex-1 flex-col gap-4 sm:gap-6'>
        <div>
          {/* 目录还没回来时先显示地址里的分组名：比一个空白标题更少突兀 */}
          <h2 className='text-2xl font-bold tracking-tight'>
            {group?.label ?? groupKey}
          </h2>
          <p className='text-muted-foreground'>
            {group?.description ?? '该分组的配置项由后端目录接口提供。'}
          </p>
        </div>

        {catalogQuery.isError && (
          <Alert variant='destructive'>
            <AlertTriangle />
            <AlertDescription className='flex flex-wrap items-center gap-2'>
              <span className='flex-1'>
                {describeFailure(catalogQuery.error)}
              </span>
              <Button
                variant='outline'
                size='sm'
                onClick={() => void catalogQuery.refetch()}
                disabled={catalogQuery.isFetching}
              >
                重试
              </Button>
            </AlertDescription>
          </Alert>
        )}

        {catalogQuery.isPending && (
          <Card className='gap-0 overflow-hidden py-0'>
            <CardContent className='space-y-4 p-4'>
              <Skeleton className='h-4 w-40' />
              <Skeleton className='h-3 w-full max-w-md' />
              <Skeleton className='h-9 w-full max-w-sm' />
            </CardContent>
          </Card>
        )}

        {catalog && !group && (
          <Card>
            <CardHeader>
              <CardTitle className='flex items-center gap-2'>
                <Inbox className='size-5 opacity-40' aria-hidden='true' />
                没有这个配置分组
              </CardTitle>
              <CardDescription>
                {`地址里的分组是「${groupKey}」，后端返回的目录里没有它。可能是旧书签，也可能这一版部署没有开放该分组。`}
              </CardDescription>
            </CardHeader>
            <CardContent className='space-y-2'>
              {catalog.groups.length === 0 ? (
                <p className='text-sm text-muted-foreground'>
                  后端没有返回任何配置分组，请确认接口可用后重试。
                </p>
              ) : (
                <>
                  <p className='text-sm text-muted-foreground'>可用的分组：</p>
                  <div className='flex flex-wrap gap-2'>
                    {catalog.groups.map((entry) => (
                      <Button
                        key={entry.key}
                        variant='outline'
                        size='sm'
                        asChild
                      >
                        <Link
                          to='/system-config/$group'
                          params={{ group: entry.key }}
                        >
                          {entry.label}
                        </Link>
                      </Button>
                    ))}
                  </div>
                </>
              )}
            </CardContent>
          </Card>
        )}

        {group && (
          <Card className='gap-0 overflow-hidden py-0'>
            <CardContent className='divide-y p-0'>
              {group.items.length === 0 ? (
                <p className='p-6 text-sm text-muted-foreground'>
                  这一组暂时没有可配置项（后端返回了空列表）。
                </p>
              ) : (
                group.items.map((item) => (
                  <ConfigItemCard
                    // 服务端状态变了就重挂载：草稿退回服务端真值，省掉「props → state」同步
                    key={`${item.key}@${item.is_overridden ? 'overridden' : 'default'}:${
                      item.updated_at ?? ''
                    }:${String(item.value)}`}
                    item={item}
                    busy={busyKey !== null}
                    readOnly={
                      readOnly || !canEditSystemConfigItem(item, user.role)
                    }
                    onSave={saveConfig}
                    onReset={resetConfig}
                  />
                ))
              )}
            </CardContent>
          </Card>
        )}
      </Main>
    </>
  )
}
