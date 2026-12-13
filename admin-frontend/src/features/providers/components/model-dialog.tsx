import { useMemo, useState } from 'react'
import { type Resolver, useForm } from 'react-hook-form'
import { zodResolver } from '@hookform/resolvers/zod'
import { AlertTriangle, Loader2 } from 'lucide-react'
import {
  buildModelPayload,
  createProviderModel,
  describeFailure,
  ROLE_LABELS,
  updateModel,
  type AdminModel,
  type AdminProvider,
  type ModelRole,
} from '@/lib/admin'
import {
  MAX_MODEL_DISPLAY_NAME_CHARS,
  type ModelFormValues,
} from '@/lib/schemas'
import { Alert, AlertDescription } from '@/components/ui/alert'
import { Button } from '@/components/ui/button'
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from '@/components/ui/dialog'
import {
  Form,
  FormControl,
  FormField,
  FormItem,
  FormLabel,
  FormMessage,
} from '@/components/ui/form'
import { Input } from '@/components/ui/input'
import { Label } from '@/components/ui/label'
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from '@/components/ui/select'
import { Switch } from '@/components/ui/switch'
import { modelFormSchema } from '../lib/model-form'

/** 弹窗要作用的对象：新增时 `model` 为 `null`，编辑时是被编辑的那一行。 */
export type ModelDialogTarget = {
  provider: AdminProvider
  model: AdminModel | null
}

export interface ModelDialogProps {
  /** `null` 表示弹窗关闭。 */
  target: ModelDialogTarget | null
  onOpenChange: (open: boolean) => void
  /** 保存成功：由调用方刷新该提供商的模型清单。 */
  onSaved: (providerId: string) => void
}

function draftFromModel(model: AdminModel | null): ModelFormValues {
  return {
    displayName: model?.display_name ?? '',
    contextWindow: model?.context_window?.toString() ?? '',
    maxOutputTokens: model?.max_output_tokens?.toString() ?? '',
    reasoning: Boolean(model?.reasoning),
    // 老后端/存量行读不到合法门槛时按存量默认 `user`（全员可用），不让表单因脏值卡死。
    minRole:
      model?.min_role === 'admin' || model?.min_role === 'superadmin'
        ? model.min_role
        : 'user',
    // 未知就保留未知（null）：布尔开关会把「未知」与「明确不支持」都画成关，保存时误写 false。
    supportsVision: model?.supports_vision ?? null,
  }
}

const MODEL_ROLE_OPTIONS: { value: ModelRole; label: string }[] = [
  { value: 'user', label: `${ROLE_LABELS.user}及以上` },
  { value: 'admin', label: `${ROLE_LABELS.admin}及以上` },
  { value: 'superadmin', label: `${ROLE_LABELS.superadmin}及以上` },
]

/**
 * 图片能力的三态选项与草稿值互转：`unknown` 专门留给 null（未知不拦截），
 * 与 `false`（明确不支持、带图会被服务端预检拒绝）必须分开，否则选不出「未知」。
 */
const VISION_OPTIONS = [
  { value: 'unknown', label: '未知（不拦截图片）' },
  { value: 'true', label: '支持图片' },
  { value: 'false', label: '不支持图片' },
] as const

function visionSelectValue(value: boolean | null): string {
  return value === null ? 'unknown' : String(value)
}

function visionFromSelect(value: string): boolean | null {
  return value === 'true' ? true : value === 'false' ? false : null
}

/**
 * 模型元数据的新增 / 编辑弹窗。
 *
 * 校验（两个 token 上限可留空但填了必须正整数）由 `modelDraftSchema` 承担，组件只做
 * 「打开时回填、提交时拼请求体」。此前手动添加的模型 `context_window` 永远是 null、
 * 界面上只能显示「窗口未知」，没有入口补上——这个弹窗就是那个入口。
 *
 * 新增时多一个「上游模型 ID」输入：它是路由键的组成部分，没有默认值可猜。展示名可以留空，
 * 后端会回退成 `model_id` 的最后一段（见 `lib/model-form.ts` 的说明）。
 */
export function ModelDialog({
  target,
  onOpenChange,
  onSaved,
}: ModelDialogProps) {
  const open = target !== null
  const model = target?.model ?? null
  const isCreate = target !== null && target.model === null

  return (
    <Dialog open={open} onOpenChange={onOpenChange}>
      <DialogContent className='max-h-[85vh] overflow-y-auto sm:max-w-md'>
        <DialogHeader>
          <DialogTitle>{isCreate ? '添加模型' : '编辑模型'}</DialogTitle>
          <DialogDescription>
            {target
              ? model
                ? `${model.model_id} · ${target.provider.name}`
                : `${target.provider.name}：填写上游的模型 ID，以及可选的展示名与窗口上限。`
              : ''}
          </DialogDescription>
        </DialogHeader>

        {/* 关闭即卸载（Radix Dialog 的行为）：每次打开都是一份按当前模型回填的新草稿 */}
        {target && (
          <ModelForm
            key={model?.id ?? 'new'}
            target={target}
            onSaved={onSaved}
            onClose={() => onOpenChange(false)}
          />
        )}
      </DialogContent>
    </Dialog>
  )
}

function ModelForm({
  target,
  onSaved,
  onClose,
}: {
  target: ModelDialogTarget
  onSaved: (providerId: string) => void
  onClose: () => void
}) {
  const { provider, model } = target
  const isCreate = model === null

  const [pending, setPending] = useState(false)
  const [submitError, setSubmitError] = useState<string | null>(null)
  const [modelId, setModelId] = useState('')
  const [modelIdError, setModelIdError] = useState<string | null>(null)

  // 校验 schema 随模式切换（新增允许展示名留空）。resolver 的类型必须显式钉在
  // `ModelFormValues` 上，否则 react-hook-form 会把表单值推导成 `FieldValues`
  const resolver = useMemo<Resolver<ModelFormValues>>(
    () => zodResolver(modelFormSchema(isCreate ? 'create' : 'edit')),
    [isCreate]
  )

  const form = useForm<ModelFormValues>({
    resolver,
    defaultValues: draftFromModel(model),
  })
  const { handleSubmit } = form

  const onSubmit = handleSubmit(async (values) => {
    const trimmedModelId = modelId.trim()
    // 模型 ID 不在 `modelDraftSchema` 里（编辑时不存在这个字段），单独校验
    if (isCreate && !trimmedModelId) {
      setModelIdError('请填写上游模型 ID')
      return
    }

    setPending(true)
    setSubmitError(null)
    try {
      if (model) {
        await updateModel(model.id, buildModelPayload(values))
      } else {
        await createProviderModel(provider.id, {
          ...buildModelPayload(values),
          model_id: trimmedModelId,
        })
      }
      onSaved(provider.id)
      onClose()
    } catch (err) {
      setSubmitError(describeFailure(err))
    } finally {
      setPending(false)
    }
  })

  return (
    <Form {...form}>
      <form onSubmit={onSubmit} noValidate className='space-y-4'>
        {isCreate && (
          <div className='space-y-2'>
            <Label htmlFor='admin-model-id'>上游模型 ID</Label>
            <Input
              id='admin-model-id'
              value={modelId}
              onChange={(event) => {
                setModelId(event.target.value)
                if (modelIdError) setModelIdError(null)
              }}
              placeholder='如 deepseek-chat'
              aria-invalid={modelIdError ? true : undefined}
              aria-describedby={
                modelIdError ? 'admin-model-id-error' : undefined
              }
              spellCheck={false}
              autoComplete='off'
              disabled={pending}
            />
            {modelIdError ? (
              <p
                id='admin-model-id-error'
                role='alert'
                className='text-sm text-destructive'
              >
                {modelIdError}
              </p>
            ) : (
              <p className='text-xs text-muted-foreground'>
                上游 /v1/models 里列出的 ID；展示名留空时后端取它的最后一段。
              </p>
            )}
          </div>
        )}

        <FormField
          control={form.control}
          name='displayName'
          render={({ field }) => (
            <FormItem>
              <FormLabel>显示名称</FormLabel>
              <FormControl>
                <Input
                  maxLength={MAX_MODEL_DISPLAY_NAME_CHARS}
                  placeholder={
                    isCreate ? '留空则用模型 ID 的最后一段' : undefined
                  }
                  disabled={pending}
                  {...field}
                />
              </FormControl>
              <FormMessage />
            </FormItem>
          )}
        />

        <div className='grid grid-cols-1 gap-3 sm:grid-cols-2'>
          <FormField
            control={form.control}
            name='contextWindow'
            render={({ field }) => (
              <FormItem>
                <FormLabel>上下文窗口</FormLabel>
                <FormControl>
                  <Input
                    inputMode='numeric'
                    placeholder='如 128000'
                    disabled={pending}
                    {...field}
                  />
                </FormControl>
                <FormMessage />
              </FormItem>
            )}
          />
          <FormField
            control={form.control}
            name='maxOutputTokens'
            render={({ field }) => (
              <FormItem>
                <FormLabel>最大输出 tokens</FormLabel>
                <FormControl>
                  <Input
                    inputMode='numeric'
                    placeholder='如 8192'
                    disabled={pending}
                    {...field}
                  />
                </FormControl>
                <FormMessage />
              </FormItem>
            )}
          />
        </div>
        <p className='text-xs text-muted-foreground'>
          两个上限都可留空表示未知；填了必须是正整数。修改只影响本机数据库，上游同步可能覆盖。
        </p>

        <FormField
          control={form.control}
          name='reasoning'
          render={({ field }) => (
            <div className='flex items-center justify-between gap-3 rounded-lg border px-3 py-2'>
              <div className='min-w-0 space-y-0.5'>
                <div className='text-sm font-medium'>推理模型</div>
                <p className='text-xs text-muted-foreground'>
                  决定对话里是否展示思考等级选择器。
                </p>
              </div>
              <Switch
                checked={field.value}
                onCheckedChange={field.onChange}
                aria-label={
                  model ? `推理能力 ${model.display_name}` : '该模型支持思考'
                }
                disabled={pending}
              />
            </div>
          )}
        />

        <div className='grid grid-cols-1 gap-3 sm:grid-cols-2'>
          <FormField
            control={form.control}
            name='minRole'
            render={({ field }) => (
              <FormItem>
                <FormLabel>可用角色</FormLabel>
                <Select
                  value={field.value}
                  onValueChange={field.onChange}
                  disabled={pending}
                >
                  <FormControl>
                    <SelectTrigger className='w-full' aria-label='可用角色'>
                      <SelectValue />
                    </SelectTrigger>
                  </FormControl>
                  <SelectContent>
                    {MODEL_ROLE_OPTIONS.map((option) => (
                      <SelectItem key={option.value} value={option.value}>
                        {option.label}
                      </SelectItem>
                    ))}
                  </SelectContent>
                </Select>
                <p className='text-xs text-muted-foreground'>
                  低于这一档的用户在模型清单里看不到它，也不能在对话里点名使用。
                </p>
                <FormMessage />
              </FormItem>
            )}
          />
          <FormField
            control={form.control}
            name='supportsVision'
            render={({ field }) => (
              <FormItem>
                <FormLabel>图片支持</FormLabel>
                <Select
                  value={visionSelectValue(field.value)}
                  onValueChange={(value) =>
                    field.onChange(visionFromSelect(value))
                  }
                  disabled={pending}
                >
                  <FormControl>
                    <SelectTrigger className='w-full' aria-label='图片支持'>
                      <SelectValue />
                    </SelectTrigger>
                  </FormControl>
                  <SelectContent>
                    {VISION_OPTIONS.map((option) => (
                      <SelectItem key={option.value} value={option.value}>
                        {option.label}
                      </SelectItem>
                    ))}
                  </SelectContent>
                </Select>
                <p className='text-xs text-muted-foreground'>
                  选「不支持」后，带图片的对话会在调模型前被直接拒绝。
                </p>
                <FormMessage />
              </FormItem>
            )}
          />
        </div>

        {submitError && (
          <Alert variant='destructive'>
            <AlertTriangle />
            <AlertDescription>{submitError}</AlertDescription>
          </Alert>
        )}

        <DialogFooter>
          <Button
            type='button'
            variant='outline'
            size='sm'
            onClick={onClose}
            disabled={pending}
          >
            取消
          </Button>
          <Button
            type='submit'
            size='sm'
            disabled={pending}
            className='gap-1.5'
          >
            {pending && (
              <Loader2 className='size-3.5 animate-spin' aria-hidden='true' />
            )}
            {isCreate ? '添加' : '保存'}
          </Button>
        </DialogFooter>
      </form>
    </Form>
  )
}
