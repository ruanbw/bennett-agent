import { useMemo } from 'react'
import { useQueries, useQuery } from '@tanstack/react-query'
import { getRouteApi, Link } from '@tanstack/react-router'
import {
  AlertTriangle,
  ArrowRight,
  Boxes,
  Gauge,
  Server,
  UserX,
  Users,
} from 'lucide-react'
import {
  billedTokenTotal,
  describeFailure,
  formatTokenCount,
  getAdminUsageSummary,
  listProviderModels,
  listProviders,
  listUsers,
  type AdminModel,
} from '@/lib/admin'
import { isSuperadmin } from '@/lib/auth'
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
import { Header } from '@/components/layout/header'
import { Main } from '@/components/layout/main'
import { ProfileDropdown } from '@/components/profile-dropdown'
import { Search } from '@/components/search'
import { ThemeSwitch } from '@/components/theme-switch'
import { IssuesPanel, type Issue } from './components/issues-panel'
import { ProvidersOverviewTable } from './components/providers-overview-table'
import { StatCard } from './components/stat-card'

const route = getRouteApi('/_authenticated')

/**
 * 概览页：进后台先看「现在是什么状况」，而不是直接落进一个可编辑的列表。
 *
 * 内容都是**已有接口的派生**，没有新增后端端点：
 *
 * - 统计卡：提供商总数 / 已启用、模型总数 / 可路由（提供商与模型都启用）、用户总数、
 *   被封禁账号数。数字来自两个列表接口的组合，一次查询算完。
 * - 本月 token 卡：全站本月用量（`GET /api/admin/usage/summary`），主数字是计费口径
 *   合计 prompt + completion，缓存命中是 prompt 的子集不重复计入（卡上不展示）、
 *   小字是轮次数。没有用量详情页所以不跳链接；取数失败只把这张卡降级成「—」，
 *   不进顶部错误条、不连累其他统计。
 * - 需要处理：没有提供商的模型、没有设置默认模型、被封禁账号、无法路由的提供商
 *   （启用但零可用模型：对话里选不到任何模型，属于「看起来正常但实际坏了」）。
 * - 提供商一览：只读的小表，点进去才是管理页。
 *
 * 刻意不做图表：这个后台的数据量级是个位数到几十，折线图只会把「3 个提供商」画成
 * 一条直线。要看的异常用清单列出来，比图更直接。
 */
export function Overview() {
  const { user } = route.useRouteContext()
  const canManageRoles = isSuperadmin(user)

  const providersQuery = useQuery({
    queryKey: queryKeys.providers,
    queryFn: listProviders,
  })

  const providers = useMemo(
    () => providersQuery.data ?? [],
    [providersQuery.data]
  )

  /**
   * 每个提供商的模型清单状态。
   *
   * `combine` 把 `useQueries` 的数组结果压成一张 Map：直接对返回值 `useMemo` 会被
   * `@tanstack/query/no-unstable-deps` 拦下（数组每次渲染都是新引用），而把 Map 放进
   * 普通变量又会让依赖它的几个 useMemo 每渲染都失效。`combine` 的结果按查询结果做结构
   * 比较，引用是稳定的。
   */
  const modelStateByProvider = useQueries({
    queries: providers.map((provider) => ({
      queryKey: queryKeys.providerModels(provider.id),
      queryFn: () => listProviderModels(provider.id),
      enabled: providersQuery.isSuccess,
    })),
    combine: (results) => {
      const map = new Map<
        string,
        { models: AdminModel[] | null; error: unknown }
      >()
      providers.forEach((provider, index) => {
        const result = results[index]
        map.set(provider.id, {
          models: result?.data ?? null,
          error: result?.isError ? result.error : null,
        })
      })
      return map
    },
  })

  const bannedQuery = useQuery({
    queryKey: queryKeys.users({
      query: '',
      status: 'banned',
      limit: 1,
      offset: 0,
    }),
    queryFn: () => listUsers({ status: 'banned', limit: 1, offset: 0 }),
  })

  const allUsersQuery = useQuery({
    queryKey: queryKeys.users({
      query: '',
      status: 'all',
      limit: 1,
      offset: 0,
    }),
    queryFn: () => listUsers({ status: 'all', limit: 1, offset: 0 }),
  })

  // 本月用量单独一条：失败刻意不进下面的 `error`（顶部错误条只报配置类查询），
  // 只让用量卡显示「—」占位——概览页其余数字仍要能看。
  const usageQuery = useQuery({
    queryKey: queryKeys.usageSummary,
    queryFn: getAdminUsageSummary,
  })

  const allModelsLoaded =
    providers.length > 0 &&
    providers.every((p) => modelStateByProvider.get(p.id)?.models != null)
  const failedModelCount = providers.filter(
    (p) => modelStateByProvider.get(p.id)?.error != null
  ).length

  const stats = useMemo(() => {
    const enabledProviders = providers.filter(
      (provider) => provider.enabled
    ).length
    const totalModels = providers.reduce(
      (sum, provider) => sum + provider.model_count,
      0
    )
    return { providers: providers.length, enabledProviders, totalModels }
  }, [providers])

  const routableCount = useMemo(() => {
    if (!allModelsLoaded) return null
    return providers.reduce((sum, provider) => {
      if (!provider.enabled) return sum
      const models = modelStateByProvider.get(provider.id)?.models ?? []
      return sum + models.filter((model) => model.enabled).length
    }, 0)
  }, [allModelsLoaded, providers, modelStateByProvider])

  const defaultModel = useMemo(() => {
    if (!allModelsLoaded) return undefined
    for (const provider of providers) {
      const found = modelStateByProvider
        .get(provider.id)
        ?.models?.find((m) => m.is_default)
      if (found) return found
    }
    return null
  }, [allModelsLoaded, providers, modelStateByProvider])

  const issues = useMemo<Issue[]>(() => {
    const list: Issue[] = []

    if (providersQuery.isSuccess && providers.length === 0) {
      list.push({
        id: 'no-provider',
        tone: 'danger',
        title: '还没有配置任何模型提供商',
        detail: '对话里选不到任何模型，用户无法开始提问。',
        to: '/providers',
        cta: '去添加',
      })
    }

    if (failedModelCount > 0) {
      list.push({
        id: 'model-query-failed',
        tone: 'danger',
        title: `${failedModelCount} 个提供商的模型清单拉取失败`,
        detail:
          '下面的「没有可用模型」「没有默认模型」两项因此无法判断，请到提供商页重试。',
        to: '/providers',
        cta: '去重试',
      })
    }

    const silentProviders = providers.filter((provider) => {
      const models = modelStateByProvider.get(provider.id)?.models
      return (
        provider.enabled && models != null && models.every((m) => !m.enabled)
      )
    })
    if (silentProviders.length > 0) {
      list.push({
        id: 'silent-provider',
        tone: 'warn',
        title: `${silentProviders.length} 个已启用的提供商没有可用模型`,
        detail: `${silentProviders.map((p) => p.name).join('、')}：对话里选不到它们的模型，点「同步模型」拉一次上游清单。`,
        to: '/providers',
        cta: '去同步',
      })
    }

    if (allModelsLoaded && defaultModel === null) {
      list.push({
        id: 'no-default',
        tone: 'warn',
        title: '没有设置默认模型',
        detail: '新会话的初始模型会取路由后的第一个可用模型，结果不可预测。',
        to: '/providers',
        cta: '去设置',
      })
    }

    const banned = bannedQuery.data?.total ?? 0
    if (banned > 0) {
      list.push({
        id: 'banned',
        tone: 'warn',
        title: `${banned} 个账号处于封禁状态`,
        detail: '它们无法登录；确认是不是预期的。',
        to: '/users',
        cta: '查看账号',
      })
    }

    return list
  }, [
    providers,
    modelStateByProvider,
    allModelsLoaded,
    defaultModel,
    failedModelCount,
    providersQuery.isSuccess,
    bannedQuery.data?.total,
  ])

  const error = providersQuery.error ?? bannedQuery.error ?? allUsersQuery.error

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
            <h2 className='text-2xl font-bold tracking-tight'>概览</h2>
            <p className='text-muted-foreground'>
              当前配置的总体状况，以及需要处理的问题。点配置类卡片进对应的管理页。
            </p>
          </div>
          <Button variant='outline' size='sm' asChild>
            <Link to='/providers'>
              管理提供商
              <ArrowRight className='size-3.5' />
            </Link>
          </Button>
        </div>

        {error ? (
          <Alert variant='destructive'>
            <AlertTriangle />
            <AlertDescription>{describeFailure(error)}</AlertDescription>
          </Alert>
        ) : null}

        <div className='grid grid-cols-1 gap-4 sm:grid-cols-2 xl:grid-cols-5'>
          <StatCard
            icon={Server}
            label='提供商'
            value={stats.providers}
            hint={
              stats.providers === 0
                ? '尚未配置'
                : `已启用 ${stats.enabledProviders} 个`
            }
            to='/providers'
            loading={providersQuery.isPending}
          />
          <StatCard
            icon={Boxes}
            label='模型总数'
            value={stats.totalModels}
            hint={
              routableCount === null
                ? '正在统计可路由数量…'
                : `其中可路由 ${routableCount} 个`
            }
            to='/providers'
            loading={providersQuery.isPending}
          />
          <StatCard
            icon={Users}
            label='用户'
            value={allUsersQuery.data?.total ?? 0}
            hint={
              canManageRoles ? '可在此封禁与管理角色' : '角色管理需超级管理员'
            }
            to='/users'
            loading={allUsersQuery.isPending}
          />
          <StatCard
            icon={UserX}
            label='已封禁'
            value={bannedQuery.data?.total ?? 0}
            hint='无法登录，会话已失效'
            to='/users'
            loading={bannedQuery.isPending}
          />
          {/* 纯展示：无用量详情页，不给 to、不造假链接。主数字 = prompt + completion
              （缓存是 prompt 子集，不计入）；取数失败降级为「—」，不进顶部错误条。 */}
          <StatCard
            icon={Gauge}
            label='本月 token'
            value={
              usageQuery.data
                ? formatTokenCount(billedTokenTotal(usageQuery.data))
                : '—'
            }
            hint={
              usageQuery.data
                ? `共 ${formatTokenCount(usageQuery.data.turns)} 轮`
                : usageQuery.isError
                  ? '全站用量暂不可用'
                  : '本月全站 token 合计'
            }
            loading={usageQuery.isPending}
          />
        </div>

        <Card>
          <CardHeader>
            <CardTitle>需要处理</CardTitle>
            <CardDescription>
              {issues.length === 0 &&
              (providersQuery.isPending || !allModelsLoaded)
                ? '正在检查…'
                : '每一条都是一个具体、可点的下一步。'}
            </CardDescription>
          </CardHeader>
          <CardContent>
            <IssuesPanel
              issues={issues}
              loading={providersQuery.isPending || !allModelsLoaded}
            />
          </CardContent>
        </Card>

        <Card>
          <CardHeader className='flex flex-row items-center justify-between'>
            <div>
              <CardTitle>提供商一览</CardTitle>
              <CardDescription>
                只读视图，编辑请进「模型提供商」。
              </CardDescription>
            </div>
            <Button variant='ghost' size='sm' asChild>
              <Link to='/providers'>查看全部</Link>
            </Button>
          </CardHeader>
          <CardContent>
            <ProvidersOverviewTable
              providers={providers}
              loading={providersQuery.isPending}
              stateByProvider={modelStateByProvider}
            />
          </CardContent>
        </Card>
      </Main>
    </>
  )
}
