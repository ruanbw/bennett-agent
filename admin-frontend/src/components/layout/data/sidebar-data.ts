import { LayoutDashboard, Server, Users } from 'lucide-react'
import { type SidebarData } from '../types'

/**
 * 侧边栏导航表。
 *
 * 只有实际存在的三个页面：后台的数据量级是个位数到几十，菜单越长越像在藏东西。
 * 主题切换在顶栏，不单独占一页。
 *
 * `user` / `teams` 是上游类型要求的占位：真实用户由 `NavUser` 从路由上下文
 * （`_authenticated` 守卫探测出的 `/me` 结果）读取，不写死在这里。
 */
export const sidebarData: SidebarData = {
  user: {
    name: 'Bennett',
    email: '',
    avatar: '',
  },
  teams: [],
  navGroups: [
    {
      title: '管理',
      items: [
        {
          title: '概览',
          url: '/overview',
          icon: LayoutDashboard,
        },
        {
          title: '模型提供商',
          url: '/providers',
          icon: Server,
        },
        {
          title: '用户管理',
          url: '/users',
          icon: Users,
        },
      ],
    },
  ],
}
