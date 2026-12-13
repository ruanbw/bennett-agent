/**
 * 提供商页的展示用文案映射（纯函数，无 React 依赖）。
 *
 * 后端存的是「key 放在哪个请求头」这种机器值，界面上要看懂就得把头名写全；预设分组同理，
 * `group` 是 `overseas` / `cn` / `local` 这种 slug，菜单里必须显示中文并保持固定顺序。
 */
import { type ProviderPreset } from '@/lib/admin'

/** 认证方式：`auth_style` → 实际发送的请求头。 */
const AUTH_STYLE_LABELS: Record<string, string> = {
  bearer: 'Authorization: Bearer',
  'x-api-key': 'x-api-key',
  'x-goog-api-key': 'x-goog-api-key',
  none: '无需认证',
}

/** 认证方式的读法；未知值原样显示，不至于让界面出现空白。 */
export function describeAuthStyle(authStyle: string): string {
  return AUTH_STYLE_LABELS[authStyle] ?? authStyle
}

/** 预设分组在界面上的顺序与标题；未知分组兜底到最后。 */
const PRESET_GROUP_ORDER = ['overseas', 'cn', 'local'] as const

const PRESET_GROUP_LABELS: Record<string, string> = {
  overseas: '海外厂商',
  cn: '国内厂商',
  local: '本机网关',
}

export interface PresetGroup {
  group: string
  label: string
  items: ProviderPreset[]
}

/**
 * 按 `group` 把预设分组，顺序按 `PRESET_GROUP_ORDER`。
 *
 * 目录里出现未知分组时兜底追加：静默丢掉一个厂商，管理员只会以为后端少返了数据。
 */
export function groupPresets(
  presets: readonly ProviderPreset[]
): PresetGroup[] {
  const groups: PresetGroup[] = []

  for (const group of PRESET_GROUP_ORDER) {
    const items = presets.filter((preset) => preset.group === group)
    if (items.length > 0)
      groups.push({ group, label: PRESET_GROUP_LABELS[group] ?? group, items })
  }

  for (const preset of presets) {
    if (
      PRESET_GROUP_ORDER.includes(
        preset.group as (typeof PRESET_GROUP_ORDER)[number]
      )
    )
      continue
    const bucket = groups.find((entry) => entry.group === preset.group)
    if (bucket) bucket.items.push(preset)
    else
      groups.push({
        group: preset.group,
        label: PRESET_GROUP_LABELS[preset.group] ?? preset.group,
        items: [preset],
      })
  }

  return groups
}
