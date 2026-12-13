import { createFileRoute } from '@tanstack/react-router'
import { SystemConfig } from '@/features/system-config'

/**
 * 系统配置的动态段：`/system-config/<group key>`。
 *
 * 分组不作为搜索参数（`?group=`）：它决定整页内容，切换分组等于换页，用路径段才能让
 * 侧边栏高亮、刷新、分享链接都自然成立。分组名不做前端枚举校验——后端才是目录的权威，
 * 传一个不存在的 key 由页面给出带可用分组清单的空状态。
 */
export const Route = createFileRoute('/_authenticated/system-config/$group')({
  component: SystemConfig,
})
