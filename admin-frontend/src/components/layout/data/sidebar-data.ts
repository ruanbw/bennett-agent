import {
  Box,
  Cpu,
  Gauge,
  History,
  LayoutDashboard,
  Plug,
  ScrollText,
  Server,
  ShieldCheck,
  Users,
  Wrench,
} from 'lucide-react'
import { type SidebarData } from '../types'

/**
 * 侧边栏导航表。
 *
 * 两组：「管理」是日常操作（看概览、配提供商、管用户、查审计），「系统配置」是按领域分组的
 * 运行时开关。配置那六项对应后端 `/api/admin/system-config` 的固定分组，**菜单项在
 * 这里静态声明**，不跟着接口返回什么就渲染什么：菜单要在目录接口回来之前就能渲染，而且
 * 配置项本身会随部署增删——入口数量跟着抖动的话，管理员第二天发现少了一个菜单项，只会
 * 以为功能被砍了（少一项时页面里有针对性的空状态，见 `features/system-config`）。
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
        {
          title: '管理审计',
          url: '/audit',
          icon: History,
        },
        {
          title: '工具审计',
          url: '/tool-audit',
          icon: Wrench,
        },
      ],
    },
    {
      title: '系统配置',
      items: [
        {
          title: '模型运行时',
          url: '/system-config/model',
          icon: Cpu,
        },
        {
          title: '限流与配额',
          url: '/system-config/limits',
          icon: Gauge,
        },
        {
          title: '沙箱',
          url: '/system-config/sandbox',
          icon: Box,
        },
        {
          title: '外部集成',
          url: '/system-config/integrations',
          icon: Plug,
        },
        {
          title: '安全与权限',
          url: '/system-config/security',
          icon: ShieldCheck,
        },
        {
          title: '日志与开关',
          url: '/system-config/observability',
          icon: ScrollText,
        },
      ],
    },
  ],
}
