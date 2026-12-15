import { describe, expect, it } from 'vitest'
import { buildModelPayload, type AdminModel } from '@/lib/admin'
import {
  draftFromModel,
  modelFormSchema,
  REASONING_OPTIONS,
  triStateFromSelect,
  triStateSelectValue,
} from './model-form'

/** 一条 reasoning 未知（null）的接口行；用例只覆盖要验证的字段。 */
const unknownReasoningModel: AdminModel = {
  id: 'model-1',
  provider_id: 'provider-1',
  key: 'deepseek/deepseek-chat',
  model_id: 'deepseek-chat',
  display_name: 'DeepSeek Chat',
  description: null,
  reasoning: null,
  supported_reasoning_levels: [],
  context_window: 128_000,
  max_output_tokens: null,
  enabled: true,
  is_default: false,
  min_role: 'user',
  supports_vision: null,
  raw: null,
}

describe('draftFromModel → buildModelPayload', () => {
  it('推理能力未知（null）编辑后保存仍是 null，不被压成 false', () => {
    const draft = draftFromModel(unknownReasoningModel)

    expect(draft.reasoning).toBeNull()
    expect(modelFormSchema('edit').safeParse(draft).success).toBe(true)
    expect(buildModelPayload(draft).reasoning).toBeNull()
  })

  it('明确支持 / 不支持思考时原样回填并提交', () => {
    for (const reasoning of [true, false]) {
      const draft = draftFromModel({ ...unknownReasoningModel, reasoning })
      expect(draft.reasoning).toBe(reasoning)
      expect(buildModelPayload(draft).reasoning).toBe(reasoning)
    }
  })
})

describe('推理能力三态选项', () => {
  it('「未知」选项对应 null，与 false（明确不支持）分开', () => {
    expect(
      REASONING_OPTIONS.some(
        (option) => option.value === 'unknown' && option.label.includes('未知')
      )
    ).toBe(true)
    expect(triStateSelectValue(null)).toBe('unknown')
    expect(triStateFromSelect('unknown')).toBeNull()
    expect(triStateFromSelect(triStateSelectValue(true))).toBe(true)
    expect(triStateFromSelect(triStateSelectValue(false))).toBe(false)
  })
})
