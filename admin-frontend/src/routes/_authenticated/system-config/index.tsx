import { createFileRoute, redirect } from '@tanstack/react-router'
import { DEFAULT_SYSTEM_CONFIG_GROUP } from '@/features/system-config/lib/catalog'

/**
 * 裸路径 `/system-config` 的兜底：重定向到默认分组。
 *
 * 侧边栏每一项都指向具体分组，但手输地址、旧书签、以及「去掉最后一段」都会落到这里；
 * 不给兜底就是一个 notFound，而菜单里明明有这一页。用 `replace` 是为了不在历史里留下
 * 一个中间态——用户点「后退」应该回到上一个页面，而不是又弹回这里再跳一次。
 */
export const Route = createFileRoute('/_authenticated/system-config/')({
  beforeLoad: () => {
    throw redirect({
      to: '/system-config/$group',
      params: { group: DEFAULT_SYSTEM_CONFIG_GROUP },
      replace: true,
    })
  },
})
