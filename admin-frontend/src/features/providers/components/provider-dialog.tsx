import { useRef, useState } from 'react'
import { useForm, useWatch } from 'react-hook-form'
import { zodResolver } from '@hookform/resolvers/zod'
import { useQuery } from '@tanstack/react-query'
import {
  AlertTriangle,
  Eye,
  EyeOff,
  ExternalLink,
  KeyRound,
  Loader2,
} from 'lucide-react'
import {
  buildProviderPayload,
  createProvider,
  CUSTOM_PRESET_KEY,
  describeFailure,
  isPresetKey,
  listProviderPresets,
  updateProvider,
  type AdminProvider,
} from '@/lib/admin'
import { queryKeys } from '@/lib/query-keys'
import { providerDraftSchema, type ProviderFormValues } from '@/lib/schemas'
import { Alert, AlertDescription } from '@/components/ui/alert'
import { Button } from '@/components/ui/button'
import { Checkbox } from '@/components/ui/checkbox'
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
import {
  Select,
  SelectContent,
  SelectGroup,
  SelectItem,
  SelectLabel,
  SelectTrigger,
  SelectValue,
} from '@/components/ui/select'
import { Switch } from '@/components/ui/switch'
import { groupPresets } from '../lib/labels'

export interface ProviderDialogProps {
  open: boolean
  onOpenChange: (open: boolean) => void
  /** `null` 表示新增；否则编辑该提供商。 */
  provider: AdminProvider | null
  onSaved: () => void
}

function draftFromProvider(provider: AdminProvider | null): ProviderFormValues {
  return {
    name: provider?.name ?? '',
    baseUrl: provider?.base_url ?? '',
    // 新增从「选择厂商…」（空串）开始；编辑没有厂商下拉，地址按原值回填
    presetKey: provider ? (provider.preset_key ?? CUSTOM_PRESET_KEY) : '',
    // 密钥只进不出：后端只回掩码，编辑时输入框永远从空开始
    apiKey: '',
    enabled: provider?.enabled ?? true,
    clearApiKey: false,
    // 固定请求头随提供商保存（如 Anthropic 的 anthropic-version）：编辑时原样回填，
    // `buildProviderPayload` 才能把它回传给换地址的凭据表态守卫。
    extraHeaders: provider?.extra_headers ?? {},
  }
}

/**
 * 新增 / 编辑模型提供商的弹窗。
 *
 * ## 校验交给 `providerDraftSchema`
 *
 * 规则与文案都在 `lib/schemas.ts`（与后端 `max_length`、`base_url` 协议判断对齐），
 * 组件只用 `zodResolver` 把 issue 映射到 `formState.errors.<field>`，不再手写校验。
 *
 * ## 厂商预设
 *
 * 官方厂商的地址、认证头都是公开常识，让管理员手抄只会制造「少一个 /v1」的 404。选中
 * 预设后名称与地址自动填好（仍可改，走代理的场景用），只需再补密钥；自建 vLLM / LiteLLM /
 * 中转网关的地址不固定，选「自定义」回到手填流程。
 *
 * 预设下拉**只在新增时出现**：`buildProviderPayload` 只在创建时发送 `preset_key`，编辑时
 * 换一个预设并不会改变后端已保存的认证方式——给一个改了不生效的下拉，比没有更糟。
 *
 * ## 密钥语义
 *
 * 「留空 = 不修改」「勾选清除 = 发空串」都落在 `buildProviderPayload` 里，表单只收集草稿，
 * 避免创建与编辑两条路径各写一份 trim 规则。
 *
 * ## 草稿的寿命
 *
 * 表单在弹窗内容里，Radix 关闭时卸载 → 每次打开都是一份新草稿。旧实现关掉后仍挂在树上，
 * 必须在 effect 里手动 `reset`，否则「上次编辑 A 的名称」会带进「新增」。
 */
export function ProviderDialog({
  open,
  onOpenChange,
  provider,
  onSaved,
}: ProviderDialogProps) {
  const isEdit = provider !== null

  return (
    <Dialog open={open} onOpenChange={onOpenChange}>
      <DialogContent className='max-h-[85vh] overflow-y-auto sm:max-w-lg'>
        <DialogHeader>
          <DialogTitle>{isEdit ? '编辑提供商' : '新增提供商'}</DialogTitle>
          <DialogDescription>
            {isEdit
              ? '修改连接信息；API Key 留空表示保持已保存的密钥不变。'
              : '在「厂商」下拉里选一个上游，名称与地址会自动填好（仍可修改）；自建网关选「自定义」。'}
          </DialogDescription>
        </DialogHeader>

        <ProviderForm
          key={provider?.id ?? 'new'}
          provider={provider}
          onSaved={onSaved}
          onClose={() => onOpenChange(false)}
        />
      </DialogContent>
    </Dialog>
  )
}

function ProviderForm({
  provider,
  onSaved,
  onClose,
}: {
  provider: AdminProvider | null
  onSaved: () => void
  onClose: () => void
}) {
  const isEdit = provider !== null
  const [pending, setPending] = useState(false)
  const [showApiKey, setShowApiKey] = useState(false)
  const [submitError, setSubmitError] = useState<string | null>(null)
  const apiKeyRef = useRef<HTMLInputElement>(null)

  const form = useForm<ProviderFormValues>({
    resolver: zodResolver(providerDraftSchema),
    defaultValues: draftFromProvider(provider),
    mode: 'onSubmit',
  })
  const { handleSubmit, setValue, formState } = form

  // 用 `useWatch` 而不是 `form.watch()`：后者返回的函数无法被 React Compiler 安全记忆化
  const presetKey = useWatch({ control: form.control, name: 'presetKey' })
  const clearApiKey = useWatch({ control: form.control, name: 'clearApiKey' })

  // 预设清单只在新增时需要，且按 key 缓存：反复开关弹窗不必重复拉一遍
  const presetsQuery = useQuery({
    queryKey: queryKeys.providerPresets,
    queryFn: listProviderPresets,
    enabled: !isEdit,
  })
  const presets = presetsQuery.data ?? null
  const presetsError = presetsQuery.isError
    ? describeFailure(presetsQuery.error)
    : null

  const selectedPreset = isPresetKey(presetKey)
    ? (presets?.find((preset) => preset.key === presetKey) ?? null)
    : null
  const groupedPresets = groupPresets(presets ?? [])

  /** 换厂商：预设带出名称与地址；换回「自定义」只清地址，名称保留用户输入。 */
  const selectPreset = (key: string) => {
    const preset = isPresetKey(key)
      ? (presets?.find((item) => item.key === key) ?? null)
      : null
    setValue('presetKey', key)
    setValue('name', preset?.name ?? form.getValues('name'))
    setValue('baseUrl', preset?.base_url ?? '')
    setValue('apiKey', '')
    form.clearErrors(['name', 'baseUrl'])
  }

  const onSubmit = handleSubmit(async (values) => {
    setPending(true)
    setSubmitError(null)
    try {
      if (provider)
        await updateProvider(provider.id, buildProviderPayload(values, 'edit'))
      else await createProvider(buildProviderPayload(values, 'create'))
      onSaved()
      onClose()
    } catch (err) {
      setSubmitError(describeFailure(err))
    } finally {
      setPending(false)
    }
  })

  // 编辑时留空 = 不修改（`buildProviderPayload` 不发 base_url，后端保持原值）；
  // 新增时留空 = 用预设地址。两种语义不同，提示必须分开写，否则管理员会以为清空等于用预设。
  const baseUrlHint = selectedPreset
    ? isEdit
      ? '已按厂商预设填充；留空则保留已保存的地址。改成代理/镜像地址时认证方式仍按该厂商处理。'
      : '已按厂商预设填充；留空则使用预设地址。改成代理/镜像地址时认证方式仍按该厂商处理。'
    : '必须是以 http:// 或 https:// 开头的 OpenAI 兼容地址。'

  return (
    // noValidate：错误由 zod 统一给出（中文、带字段路径），不要让浏览器先弹原生气泡
    <Form {...form}>
      <form onSubmit={onSubmit} noValidate className='space-y-4'>
        {!isEdit && (
          <FormField
            control={form.control}
            name='presetKey'
            render={({ field }) => (
              <FormItem>
                <FormLabel>厂商</FormLabel>
                {presetsQuery.isPending ? (
                  <div className='flex items-center gap-2 py-1.5 text-sm text-muted-foreground'>
                    <Loader2
                      className='size-3.5 animate-spin'
                      aria-hidden='true'
                    />
                    正在加载厂商预设…
                  </div>
                ) : (
                  <>
                    <Select
                      value={field.value || undefined}
                      onValueChange={selectPreset}
                      disabled={pending}
                    >
                      <FormControl>
                        <SelectTrigger className='w-full' aria-label='厂商'>
                          <SelectValue placeholder='选择厂商…' />
                        </SelectTrigger>
                      </FormControl>
                      <SelectContent>
                        {groupedPresets.map(({ group, label, items }) => (
                          <SelectGroup key={group}>
                            <SelectLabel>{label}</SelectLabel>
                            {items.map((preset) => (
                              <SelectItem key={preset.key} value={preset.key}>
                                {preset.name}
                              </SelectItem>
                            ))}
                          </SelectGroup>
                        ))}
                        <SelectGroup>
                          <SelectLabel>其他</SelectLabel>
                          <SelectItem value={CUSTOM_PRESET_KEY}>
                            自定义（手动填写地址）
                          </SelectItem>
                        </SelectGroup>
                      </SelectContent>
                    </Select>
                    {presetsError && (
                      <Alert variant='destructive'>
                        <AlertTriangle />
                        <AlertDescription className='flex flex-wrap items-center gap-2'>
                          <span className='flex-1'>
                            预设加载失败：{presetsError}
                          </span>
                          <Button
                            type='button'
                            variant='outline'
                            size='sm'
                            onClick={() => void presetsQuery.refetch()}
                          >
                            重试
                          </Button>
                        </AlertDescription>
                      </Alert>
                    )}
                    {selectedPreset && (
                      <p className='text-xs text-muted-foreground'>
                        {selectedPreset.note}
                        {selectedPreset.needs_api_key && (
                          <>
                            {' '}
                            <a
                              href={selectedPreset.api_key_url}
                              target='_blank'
                              rel='noreferrer'
                              className='inline-flex items-center gap-0.5 text-primary hover:underline'
                            >
                              获取 API Key
                              <ExternalLink
                                className='size-3'
                                aria-hidden='true'
                              />
                            </a>
                          </>
                        )}
                      </p>
                    )}
                  </>
                )}
                <FormMessage />
              </FormItem>
            )}
          />
        )}

        <FormField
          control={form.control}
          name='name'
          render={({ field }) => (
            <FormItem>
              <FormLabel>名称</FormLabel>
              <FormControl>
                <Input
                  placeholder='例如 DeepSeek'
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
          name='baseUrl'
          render={({ field }) => (
            <FormItem>
              <FormLabel>接口地址</FormLabel>
              <FormControl>
                <Input
                  placeholder='https://api.deepseek.com/v1'
                  spellCheck={false}
                  autoComplete='off'
                  disabled={pending}
                  {...field}
                />
              </FormControl>
              {formState.errors.baseUrl ? null : (
                <p className='text-xs text-muted-foreground'>{baseUrlHint}</p>
              )}
              <FormMessage />
            </FormItem>
          )}
        />

        <FormField
          control={form.control}
          name='apiKey'
          render={({ field }) => (
            <FormItem>
              <FormLabel>API Key</FormLabel>
              <div className='relative'>
                <KeyRound
                  className='pointer-events-none absolute start-2.5 top-1/2 size-3.5 -translate-y-1/2 text-muted-foreground'
                  aria-hidden='true'
                />
                <FormControl>
                  <Input
                    type={showApiKey ? 'text' : 'password'}
                    placeholder={
                      isEdit
                        ? '留空表示不修改'
                        : selectedPreset && !selectedPreset.needs_api_key
                          ? '本机网关通常无需密钥'
                          : 'sk-...'
                    }
                    autoComplete='new-password'
                    spellCheck={false}
                    disabled={pending || (isEdit && clearApiKey)}
                    className='px-8 pe-9'
                    {...field}
                    ref={(element) => {
                      // 显隐按钮要能聚焦回输入框，RHF 也要拿到 ref：合成一个回调 ref
                      apiKeyRef.current = element
                      field.ref(element)
                    }}
                  />
                </FormControl>
                <button
                  type='button'
                  onClick={() => {
                    setShowApiKey((visible) => !visible)
                    // 点击按钮会让输入框失焦；切完还回去，用户可以继续输入/核对
                    apiKeyRef.current?.focus()
                  }}
                  disabled={pending || (isEdit && clearApiKey)}
                  aria-label={showApiKey ? '隐藏 API Key' : '显示 API Key'}
                  aria-pressed={showApiKey}
                  className='absolute end-1 top-1/2 flex size-7 -translate-y-1/2 cursor-pointer items-center justify-center rounded-md text-muted-foreground transition hover:bg-muted hover:text-foreground focus-visible:ring-1 focus-visible:ring-ring/60 focus-visible:outline-none disabled:cursor-not-allowed disabled:opacity-50'
                >
                  {showApiKey ? (
                    <EyeOff size={14} aria-hidden='true' />
                  ) : (
                    <Eye size={14} aria-hidden='true' />
                  )}
                </button>
              </div>
              {provider && (
                <p className='text-xs text-muted-foreground'>
                  已保存的密钥：
                  <span className='font-mono'>
                    {provider.api_key_hint ?? '未设置'}
                  </span>
                </p>
              )}
              <FormMessage />
            </FormItem>
          )}
        />

        {isEdit && (
          <FormField
            control={form.control}
            name='clearApiKey'
            render={({ field }) => (
              <FormItem className='flex flex-row items-center gap-2'>
                <FormControl>
                  <Checkbox
                    checked={field.value}
                    disabled={pending}
                    onCheckedChange={(checked) => {
                      const next = checked === true
                      field.onChange(next)
                      // 勾上就清掉已输入的密钥：两者语义互斥，留着会让人以为仍会提交
                      if (next) setValue('apiKey', '')
                    }}
                  />
                </FormControl>
                <FormLabel className='cursor-pointer text-sm font-normal text-muted-foreground'>
                  清除已保存的密钥
                </FormLabel>
              </FormItem>
            )}
          />
        )}

        <FormField
          control={form.control}
          name='enabled'
          render={({ field }) => (
            <div className='flex items-center justify-between gap-3 rounded-lg border px-3 py-2'>
              <div className='min-w-0 space-y-0.5'>
                <div className='text-sm font-medium'>启用</div>
                <p className='text-xs text-muted-foreground'>
                  停用后该提供商的模型不会出现在对话的模型列表里。
                </p>
              </div>
              <Switch
                checked={field.value}
                onCheckedChange={field.onChange}
                disabled={pending}
                aria-label={
                  isEdit ? `启用提供商 ${provider?.name ?? ''}` : '启用该提供商'
                }
              />
            </div>
          )}
        />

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
            {isEdit ? '保存' : '创建'}
          </Button>
        </DialogFooter>
      </form>
    </Form>
  )
}
