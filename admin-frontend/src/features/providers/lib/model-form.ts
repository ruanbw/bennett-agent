/**
 * 模型表单的校验变体。
 *
 * `modelDraftSchema`（`lib/schemas.ts`）是唯一校验来源：上下文窗口与最大输出 tokens 的
 * 区间、思考开关的类型都取自那里，这里只按**模式**放宽一个字段——
 *
 * - 编辑：展示名必填（库里已有值，清空没有意义，后端 `ModelUpdate` 也拒绝空串）；
 * - 新增：展示名可留空，由后端回退成 `model_id` 的最后一段（`_default_display_name`），
 *   手工添加一个新模型时不该强迫管理员再想一个中文名。
 *
 * 从同一份 schema `extend` 而不是另写一份，避免两处区间/文案各自漂移。
 */
import { z } from 'zod'
import {
  MAX_MODEL_DISPLAY_NAME_CHARS,
  modelDraftSchema,
  type ModelFormValues,
} from '@/lib/schemas'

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
