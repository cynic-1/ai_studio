import { describe, expect, it } from 'vitest'
import { diffConfig, hasChanges } from '../../src/configDiff'

const effective = {
  creative: { default_resolution: '1152x640', default_duration: 7.3, auto_optimize_prompt: true },
  timeline: { transition: 'cut', transition_seconds: 0.35 },
  export: { crf: 18, preview_height: 360 },
  operations: {
    prompt_rewrite: { provider_id: 4, model: 'deepseek-v4-flash', temperature: 0.7 },
    drama_shots: { provider_id: 4, model: 'deepseek-v4-flash' },
  },
  runtime: { gpu_slots: 1 },
}

describe('diffConfig', () => {
  it('returns nothing when the form is untouched', () => {
    const form = structuredClone(effective)
    expect(diffConfig(effective, form)).toEqual({})
    expect(hasChanges(diffConfig(effective, form))).toBe(false)
  })

  it('emits only the leaf the user actually changed', () => {
    const form = structuredClone(effective)
    form.export.crf = 21
    expect(diffConfig(effective, form)).toEqual({ export: { crf: 21 } })
  })

  it('keeps untouched siblings out of the patch, including nested ones', () => {
    const form = structuredClone(effective)
    form.operations.prompt_rewrite.model = 'some-new-model'
    expect(diffConfig(effective, form)).toEqual({
      operations: { prompt_rewrite: { model: 'some-new-model' } },
    })
  })

  it('treats arrays and scalars as whole-value replacements', () => {
    const before = { tags: ['a', 'b'], name: 'x' }
    const after = { tags: ['a', 'c'], name: 'x' }
    expect(diffConfig(before, after)).toEqual({ tags: ['a', 'c'] })
  })

  it('includes a subtree that did not exist in the baseline', () => {
    const form = structuredClone(effective) as any
    form.appearance = { theme: 'light', advanced_mode: true }
    expect(diffConfig(effective, form)).toEqual({
      appearance: { theme: 'light', advanced_mode: true },
    })
  })

  it('does not bake inherited system defaults into the personal profile', () => {
    // The old behaviour: PUT the whole effective config.
    const form = structuredClone(effective)
    form.creative.default_duration = 9
    const patch = diffConfig(effective, form)
    const flattened = JSON.stringify(patch)
    expect(flattened).not.toContain('gpu_slots')
    expect(flattened).not.toContain('preview_height')
    expect(patch).toEqual({ creative: { default_duration: 9 } })
  })

  it('survives a missing or non-object baseline', () => {
    expect(diffConfig(undefined, { a: 1 })).toEqual({ a: 1 })
    expect(diffConfig(null, null)).toEqual({})
    expect(diffConfig('nope', { a: 1 })).toEqual({ a: 1 })
  })
})
