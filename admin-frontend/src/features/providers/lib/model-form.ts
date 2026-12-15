/**
 * 模型表单的校验变体。
 *
 * `modelDraftSchema`（`lib/schemas.ts`）是唯一校验来源：上下文窗口与最大输出 tokens 的
 * 区间、思考能力的三态类型都取自那里，这里只按**模式**放宽一个字段——
 *
 * - 编辑：展示名必填（库里已有值，清空没有意义，后端 `ModelUpdate` 也拒绝空串）；
 * - 新增：展示名可留空，由后端回退成 `model_id` 的最后一段（`_default_display_name`），
 *   手工添加一个新模型时不该强迫管理员再想一个中文名。
 *
 * 从同一份 schema `extend` 而不是另写一份，避免两处区间/文案各自漂移。
 */
import { z } from 'zod'
import type { AdminModel } from '@/lib/admin'
import {
  MAX_MODEL_DISPLAY_NAME_CHARS,
  modelDraftSchema,
  type ModelFormValues,
} from '@/lib/schemas'

/**
 * 把接口返回的模型回填成表单草稿。
 *
 * `reasoning` 的 null 表示「上游未声明」（未知），必须原样保留：`Boolean(null)` 会把它
 * 压成 false，一次无关的编辑保存就变成「明确不支持思考」，用户端的思考等级选择器消失。
 */
export function draftFromModel(model: AdminModel | null): ModelFormValues {
  return {
    displayName: model?.display_name ?? '',
    contextWindow: model?.context_window?.toString() ?? '',
    maxOutputTokens: model?.max_output_tokens?.toString() ?? '',
    reasoning: model?.reasoning ?? null,
    // 老后端/存量行读不到合法门槛时按存量默认 `user`（全员可用），不让表单因脏值卡死。
    minRole:
      model?.min_role === 'admin' || model?.min_role === 'superadmin'
        ? model.min_role
        : 'user',
    // 未知就保留未知（null）：布尔开关会把「未知」与「明确不支持」都画成关，保存时误写 false。
    supportsVision: model?.supports_vision ?? null,
  }
}

/**
 * 布尔能力的三态选项与草稿值互转：`unknown` 专门留给 null（未知），
 * 与 `false`（明确不支持）必须分开，否则选不出「未知」。
 */
export function triStateSelectValue(value: boolean | null): string {
  return value === null ? 'unknown' : String(value)
}

export function triStateFromSelect(value: string): boolean | null {
  return value === 'true' ? true : value === 'false' ? false : null
}

/** 推理能力的三态选项：未知（null）仍会展示思考等级选择器，与「明确不支持」不同。 */
export const REASONING_OPTIONS = [
  { value: 'unknown', label: '未知（上游未声明）' },
  { value: 'true', label: '支持思考' },
  { value: 'false', label: '不支持思考' },
] as const

/**
 * 教 zod 的类型：两个分支的输入/输出都是同一形状，resolver 才能钉在 `ModelFormValues`
 * 上（默认的 `unknown` 输入会让 react-hook-form 把表单值推导成 `FieldValues`）。
 */
export type ModelFormSchema = z.ZodType<ModelFormValues, ModelFormValues>

/** 新增模式的草稿：除展示名可留空外，其余规则与编辑完全一致。 */
const createModelDraftSchema: ModelFormSchema = modelDraftSchema.extend({
  displayName: z
    .string()
    .trim()
    .max(
      MAX_MODEL_DISPLAY_NAME_CHARS,
      `名称最多 ${MAX_MODEL_DISPLAY_NAME_CHARS} 字`
    ),
})

/** 按模式挑 schema。 */
export function modelFormSchema(mode: 'create' | 'edit'): ModelFormSchema {
  return mode === 'create' ? createModelDraftSchema : modelDraftSchema
}
