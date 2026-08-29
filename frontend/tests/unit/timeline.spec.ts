import { describe, expect, it } from 'vitest'

const raw = {
  clips: [{ id: 'c1' }],
  bgm: { asset_id: '不使用背景音乐', gain: 0.4 },
  subtitle: {},
}
import {
  cleanSelection,
  isTimelineDirty,
  normalizeTimeline,
  serializeTimeline,
  timelineSnapshot,
} from '../../src/timeline'

describe('cleanSelection', () => {
  it('treats every representation of "nothing selected" as null', () => {
    for (const value of [null, undefined, '', '   ']) expect(cleanSelection(value)).toBe(null)
  })

  it('rejects the option labels that a buggy <option :value="undefined"> persisted', () => {
    // Regression: Vue drops a null `value` attribute on <option>, so the DOM
    // fell back to the option text and these strings became asset ids.
    expect(cleanSelection('不使用背景音乐')).toBe(null)
    expect(cleanSelection('请选择 SRT')).toBe(null)
    expect(cleanSelection('undefined')).toBe(null)
    expect(cleanSelection('null')).toBe(null)
  })

  it('keeps a real asset id', () => {
    expect(cleanSelection('asset_1a2b3c')).toBe('asset_1a2b3c')
  })
})

describe('normalizeTimeline / serializeTimeline', () => {
  it('maps missing or corrupted ids to "" so the empty option is selectable', () => {
    const normalized = normalizeTimeline(raw)
    expect(normalized.bgm.asset_id).toBe('')
    expect(normalized.subtitle.asset_id).toBe('')
    expect(normalized.export).toEqual({})
    expect(normalized.clips).toHaveLength(1)
  })

  it('is idempotent for a clean timeline', () => {
    const once = normalizeTimeline(raw)
    expect(normalizeTimeline(once)).toEqual(once)
  })

  it('sends null — never the "" sentinel — to the API', () => {
    const wire = serializeTimeline(normalizeTimeline(raw))
    expect(wire.bgm.asset_id).toBe(null)
    expect(wire.subtitle.asset_id).toBe(null)
  })

  it('does not mutate the object it normalises', () => {
    normalizeTimeline(raw)
    expect(raw.bgm.asset_id).toBe('不使用背景音乐')
    expect((raw.subtitle as any).asset_id).toBeUndefined()
  })

  it('tolerates a null timeline', () => {
    expect(normalizeTimeline(null)).toBe(null)
  })
})

describe('isTimelineDirty', () => {
  it('is clean when the timeline matches the last saved snapshot', () => {
    const timeline = normalizeTimeline(raw)
    expect(isTimelineDirty(timeline, timelineSnapshot(timeline))).toBe(false)
  })

  it('detects a value change and a clip reorder', () => {
    const timeline = normalizeTimeline(raw)
    expect(isTimelineDirty({ ...timeline, bgm: { ...timeline.bgm, gain: 0.9 } },
      timelineSnapshot(timeline))).toBe(true)

    const many = normalizeTimeline({ ...raw, clips: [{ id: 'c1' }, { id: 'c2' }] })
    const saved = timelineSnapshot(many)
    const reordered = { ...many, clips: [{ id: 'c2' }, { id: 'c1' }] }
    expect(isTimelineDirty(reordered, saved)).toBe(true)
  })
})
