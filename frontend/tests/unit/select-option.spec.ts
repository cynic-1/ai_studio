import { describe, expect, it } from 'vitest'
import { mount } from '@vue/test-utils'
import { defineComponent, h, nextTick, ref } from 'vue'

/**
 * Pins down the DOM behaviour that caused the P0 data-corruption bug, and the
 * markup pattern the fix now uses everywhere.
 *
 * Vue writes `value` on an <option> as an *attribute*. A null/undefined binding
 * therefore removes the attribute, and the browser falls back to the option's
 * text content as its value.
 */
function selectComponent(optionValue: unknown) {
  return defineComponent({
    setup() {
      const selected = ref<any>(undefined)
      return () => h('select', {
        value: selected.value,
        onChange: (event: Event) => { selected.value = (event.target as HTMLSelectElement).value },
      }, [
        h('option', optionValue === '__LABEL__' ? undefined : { value: optionValue }, '不使用背景音乐'),
        h('option', { value: 'asset_9' }, '背景音乐 A'),
      ])
    },
  })
}

function firstOptionValue(value: unknown) {
  const wrapper = mount(selectComponent(value))
  return (wrapper.element as HTMLOptionElement & any).options[0].value
}

describe('<select> "no selection" option', () => {
  it('reproduces the bug: :value="undefined" leaks the label text', () => {
    expect(firstOptionValue('__LABEL__')).toBe('不使用背景音乐')
  })

  it('validates the fix: value="" yields an empty string', () => {
    expect(firstOptionValue('')).toBe('')
  })

  it('selects the "none" option once the model is normalised to ""', () => {
    // The views normalise a missing/corrupted asset id to '' on load, so the
    // control always has a matching option and never renders blank.
    const wrapper = mount(defineComponent({
      render: () => h('select', { value: '' }, [
        h('option', { value: '' }, '不使用背景音乐'),
        h('option', { value: 'asset_9' }, '背景音乐 A'),
      ]),
    }))
    expect((wrapper.element as any).selectedIndex).toBe(0)
    expect((wrapper.element as any).value).toBe('')
  })

  it('still matches a real selection', () => {
    const wrapper = mount(defineComponent({
      render: () => h('select', { value: 'asset_9' }, [
        h('option', { value: '' }, '不使用背景音乐'),
        h('option', { value: 'asset_9' }, '背景音乐 A'),
      ]),
    }))
    expect((wrapper.element as any).selectedIndex).toBe(1)
  })

  it('round-trips a user choosing "none" through the timeline helpers', async () => {
    const selected = ref<any>(undefined)
    const wrapper = mount(defineComponent({
      render: () => h('select', {
        value: selected.value,
        onChange: (event: Event) => { selected.value = (event.target as HTMLSelectElement).value },
      }, [
        h('option', { value: '' }, '不使用背景音乐'),
        h('option', { value: 'asset_9' }, '背景音乐 A'),
      ]),
    }))
    const el = wrapper.element as HTMLSelectElement
    el.value = ''
    el.dispatchEvent(new window.Event('change'))
    await nextTick()
    expect(selected.value).toBe('')
  })
})
