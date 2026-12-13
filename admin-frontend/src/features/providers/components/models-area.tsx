import { useState } from 'react'
import {
  AlertTriangle,
  Info,
  Loader2,
  Pencil,
  Plus,
  Search,
  Star,
  Trash2,
} from 'lucide-react'
import {
  describeFailure,
  filterAdminModels,
  formatContextWindow,
  type AdminModel,
  type AdminProvider,
} from '@/lib/admin'
import { Alert, AlertDescription } from '@/components/ui/alert'
import { Badge } from '@/components/ui/badge'
import { Button } from '@/components/ui/button'
import { Input } from '@/components/ui/input'
import { Switch } from '@/components/ui/switch'
import {
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableHeader,
  TableRow,
} from '@/components/ui/table'

/** 模型清单默认平铺几行，超出折叠（一个 LiteLLM 网关常暴露上百个模型）。 */
const VISIBLE_MODELS_COLLAPSED = 8

export interface ModelsAreaProps {
  provider: AdminProvider
  models: AdminModel[]
  /** 还没有数据也没有错误：正在拉取。 */
  loading: boolean
  /** 拉取失败的原因；有值时给出可重试的提示条，而不是显示「暂无模型」。 */
  error: unknown
  onRetry: () => void
  /** 任一写操作进行中：统一禁用，避免并发改出难以解释的中间状态。 */
  busy: boolean
  onBulkEnabled: (enabled: boolean) => void
  onToggleModel: (model: AdminModel) => void
  onSetDefault: (model: AdminModel) => void
  onEditModel: (model: AdminModel) => void
  onShowDetail: (model: AdminModel) => void
  onRequestDelete: (model: AdminModel) => void
  onAddModel: () => void
}

/**
 * 展开行里的模型子表。
 *
 * 自己持有过滤与折叠状态（每次展开都是「我要看这一个提供商的模型」），数据来自父级的
 * query 缓存。过滤是纯前端：模型清单本来就整份在手里。
 *
 * 加载 / 失败 / 空三种状态必须分开：把「后端 500」显示成「暂无模型」，管理员会去点同步
 * 而不是重试，越点越糊涂。
 */
export function ModelsArea({
  provider,
  models,
  loading,
  error,
  onRetry,
  busy,
  onBulkEnabled,
  onToggleModel,
  onSetDefault,
  onEditModel,
  onShowDetail,
  onRequestDelete,
  onAddModel,
}: ModelsAreaProps) {
  const [filter, setFilter] = useState('')
  const [showAll, setShowAll] = useState(false)

  const visible = filterAdminModels(models, filter)
  // 过滤优先，其次才是展开：一百多个模型全平铺会把页面变成一堵墙
  const collapsed =
    filter.trim() === '' &&
    !showAll &&
    visible.length > VISIBLE_MODELS_COLLAPSED
  const shown = collapsed ? visible.slice(0, VISIBLE_MODELS_COLLAPSED) : visible
  const enabledCount = models.filter((model) => model.enabled).length
  const columnCount = 4

  return (
    <div className='space-y-3'>
      {error != null && (
        <Alert variant='destructive'>
          <AlertTriangle />
          <AlertDescription className='flex flex-wrap items-center gap-2'>
            <span className='flex-1'>
              模型清单拉取失败：{describeFailure(error)}
            </span>
            <Button
              variant='outline'
              size='sm'
              onClick={onRetry}
              disabled={busy}
            >
              重试
            </Button>
          </AlertDescription>
        </Alert>
      )}

      <div className='flex flex-wrap items-center gap-2'>
        <span className='text-sm font-medium'>{provider.name} 的模型</span>
        <span className='text-xs text-muted-foreground'>
          {models.length === 0
            ? '暂无'
            : `共 ${models.length} 个，已启用 ${enabledCount} 个`}
        </span>

        <div className='ms-auto flex flex-wrap items-center gap-1.5'>
          {models.some((model) => !model.enabled) && (
            <Button
              variant='outline'
              size='sm'
              disabled={busy}
              onClick={() => onBulkEnabled(true)}
            >
              全部启用
            </Button>
          )}
          {models.some((model) => model.enabled) && (
            <Button
              variant='ghost'
              size='sm'
              disabled={busy}
              onClick={() => onBulkEnabled(false)}
            >
              全部停用
            </Button>
          )}
          <Button
            variant='outline'
            size='sm'
            disabled={busy || loading}
            onClick={onAddModel}
          >
            <Plus aria-hidden='true' />
            添加模型
          </Button>
          <div className='relative w-full max-w-56 min-w-40'>
            <Search
              className='pointer-events-none absolute start-2 top-1/2 size-3.5 -translate-y-1/2 text-muted-foreground'
              aria-hidden='true'
            />
            <Input
              value={filter}
              onChange={(event) => setFilter(event.target.value)}
              placeholder='过滤模型（ID 或名称）'
              aria-label={`过滤 ${provider.name} 的模型`}
              className='h-8 ps-7'
            />
          </div>
        </div>
      </div>

      <div className='overflow-hidden rounded-lg border bg-background'>
        <Table>
          <TableHeader>
            <TableRow>
              <TableHead className='w-full'>模型</TableHead>
              <TableHead>上下文</TableHead>
              <TableHead>启用</TableHead>
              <TableHead className='text-end'>操作</TableHead>
            </TableRow>
          </TableHeader>
          <TableBody>
            {loading ? (
              <TableRow>
                <TableCell colSpan={columnCount} className='h-24 text-center'>
                  <span
                    role='status'
                    className='inline-flex items-center gap-2 text-sm text-muted-foreground'
                  >
                    <Loader2
                      className='size-4 animate-spin'
                      aria-hidden='true'
                    />
                    正在加载模型…
                  </span>
                </TableCell>
              </TableRow>
            ) : error != null && models.length === 0 ? (
              // 失败且没有任何缓存数据：不要显示「暂无模型」——那句话会把「后端 500」
              // 说成「上游没给模型」，管理员会去点同步而不是重试
              <TableRow>
                <TableCell colSpan={columnCount} className='h-24 text-center'>
                  <div className='flex flex-col items-center gap-2 text-sm text-muted-foreground'>
                    模型清单拉取失败，请重试
                    <Button
                      variant='outline'
                      size='sm'
                      onClick={onRetry}
                      disabled={busy}
                    >
                      重试
                    </Button>
                  </div>
                </TableCell>
              </TableRow>
            ) : visible.length === 0 ? (
              <TableRow>
                <TableCell
                  colSpan={columnCount}
                  className='h-24 text-center text-sm text-muted-foreground'
                >
                  {filter.trim()
                    ? `没有匹配「${filter.trim()}」的模型`
                    : '暂无模型：点「同步」从上游拉取，或用「添加模型」手工添加。'}
                </TableCell>
              </TableRow>
            ) : (
              shown.map((model) => (
                <TableRow key={model.id}>
                  <TableCell className='whitespace-normal'>
                    <div className='flex flex-wrap items-center gap-1.5'>
                      <span
                        className='text-sm font-medium'
                        title={model.description ?? model.display_name}
                      >
                        {model.display_name}
                      </span>
                      {model.reasoning && <Badge>推理</Badge>}
                      {model.is_default && (
                        <Badge variant='secondary'>
                          <Star className='fill-current' aria-hidden='true' />
                          默认
                        </Badge>
                      )}
                      {!model.enabled && (
                        <Badge variant='outline'>已停用</Badge>
                      )}
                    </div>
                    <code className='mt-0.5 block font-mono text-xs break-all text-muted-foreground'>
                      {model.model_id}
                    </code>
                  </TableCell>
                  <TableCell
                    className='text-sm text-muted-foreground'
                    title={
                      model.max_output_tokens
                        ? `最大输出 ${model.max_output_tokens} tokens`
                        : undefined
                    }
                  >
                    {formatContextWindow(model.context_window)}
                  </TableCell>
                  <TableCell>
                    <Switch
                      checked={model.enabled}
                      onCheckedChange={() => onToggleModel(model)}
                      aria-label={`${model.enabled ? '停用' : '启用'}模型 ${model.display_name}（${model.model_id}）`}
                      disabled={busy}
                    />
                  </TableCell>
                  <TableCell>
                    <div className='flex items-center justify-end gap-1'>
                      <Button
                        variant='ghost'
                        size='sm'
                        onClick={() => onShowDetail(model)}
                        disabled={busy}
                        aria-label={`查看 ${model.display_name} 的详情与原始数据`}
                      >
                        <Info aria-hidden='true' />
                      </Button>
                      {model.enabled && !model.is_default && (
                        <Button
                          variant='ghost'
                          size='sm'
                          onClick={() => onSetDefault(model)}
                          disabled={busy}
                          aria-label={`将 ${model.display_name} 设为默认模型`}
                        >
                          设为默认
                        </Button>
                      )}
                      <Button
                        variant='ghost'
                        size='sm'
                        onClick={() => onEditModel(model)}
                        disabled={busy}
                        aria-label={`编辑模型 ${model.display_name}`}
                      >
                        <Pencil aria-hidden='true' />
                      </Button>
                      <Button
                        variant='ghost'
                        size='sm'
                        onClick={() => onRequestDelete(model)}
                        disabled={busy}
                        aria-label={`删除模型 ${model.display_name}`}
                        className='text-destructive hover:bg-destructive/10 hover:text-destructive'
                      >
                        <Trash2 aria-hidden='true' />
                      </Button>
                    </div>
                  </TableCell>
                </TableRow>
              ))
            )}
          </TableBody>
        </Table>
      </div>

      {collapsed && (
        <Button
          variant='ghost'
          size='sm'
          onClick={() => setShowAll(true)}
          className='w-full border border-dashed text-muted-foreground'
        >
          展开全部（还有 {visible.length - VISIBLE_MODELS_COLLAPSED} 个）
        </Button>
      )}
      {!collapsed &&
        showAll &&
        filter.trim() === '' &&
        models.length > VISIBLE_MODELS_COLLAPSED && (
          <Button
            variant='ghost'
            size='sm'
            onClick={() => setShowAll(false)}
            className='w-full border border-dashed text-muted-foreground'
          >
            收起，只看前 {VISIBLE_MODELS_COLLAPSED} 个
          </Button>
        )}
    </div>
  )
}
