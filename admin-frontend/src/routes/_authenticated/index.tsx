import { createFileRoute, redirect } from '@tanstack/react-router'

/** 后台首页统一落在概览页；`/` 只是入口别名。 */
export const Route = createFileRoute('/_authenticated/')({
  beforeLoad: () => {
    throw redirect({ to: '/overview', replace: true })
  },
})
