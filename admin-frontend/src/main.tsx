import { StrictMode } from 'react'
import ReactDOM from 'react-dom/client'
import { QueryClientProvider } from '@tanstack/react-query'
import { RouterProvider, createRouter } from '@tanstack/react-router'
import { toast } from 'sonner'

import { DirectionProvider } from './context/direction-provider'
import { FontProvider } from './context/font-provider'
import { ThemeProvider } from './context/theme-provider'
import { describeFailure } from './lib/admin'
import {
  createUnauthorizedHandler,
  queryClient,
  setUnauthorizedHandler,
} from './lib/query-client'
// Generated Routes
import { routeTree } from './routeTree.gen'
// Styles
import './styles/index.css'

// Create a new router instance
const router = createRouter({
  routeTree,
  context: { queryClient },
  defaultPreload: 'intent',
  defaultPreloadStaleTime: 0,
})

/**
 * 401 的处理：清缓存 + 重新执行路由守卫。
 *
 * `router.invalidate()` 会重跑 `_authenticated` 的 beforeLoad，也就是重新探测
 * `/api/auth/me`：代理偶发回一个 401 时探测成功就原地恢复；确认凭据失效才由守卫
 * 带原路径回登录页。**不做**「见到 401 就直接登出」——那会把一次网络抖动变成
 * 一次重新输密码。
 */
setUnauthorizedHandler(
  createUnauthorizedHandler(queryClient, () => {
    void router.invalidate()
  }),
)

// 写操作的失败统一走 toast。后端已经写了中文业务说明（`AdminApiError.message`），
// 没有状态码也没有 detail 的网络故障才走兜底文案。
queryClient.setDefaultOptions({
  mutations: {
    retry: false,
    onError: (error) => toast.error(describeFailure(error)),
  },
})

// Register the router instance for type safety
declare module '@tanstack/react-router' {
  interface Register {
    router: typeof router
  }
}

// Render the app
const rootElement = document.getElementById('root')!
if (!rootElement.innerHTML) {
  const root = ReactDOM.createRoot(rootElement)
  root.render(
    <StrictMode>
      <QueryClientProvider client={queryClient}>
        <ThemeProvider>
          <FontProvider>
            <DirectionProvider>
              <RouterProvider router={router} />
            </DirectionProvider>
          </FontProvider>
        </ThemeProvider>
      </QueryClientProvider>
    </StrictMode>
  )
}
