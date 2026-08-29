/**
 * Timeline selection helpers.
 *
 * A `<select>` option that means "nothing selected" must use `value=""`.
 * Vue writes `value` on an `<option>` as an *attribute*, so `:value="undefined"`
 * removes it and the DOM falls back to the option's text — which is how
 * "不使用背景音乐" ended up persisted as an asset id.
 */
export const EMPTY_SELECTION_TOKENS = new Set([
  'undefined', 'null', 'none', '不使用背景音乐', '请选择 srt',
])

/** Normalise any representation of "no selection" to null. */
export function cleanSelection(value: unknown): string | null {
  if (value === null || value === undefined) return null
  const text = String(value).trim()
  if (!text) return null
  return EMPTY_SELECTION_TOKENS.has(text.toLowerCase()) ? null : text
}

/** Stable snapshot used to detect unsaved timeline edits. */
export function timelineSnapshot(value: unknown): string {
  return JSON.stringify(value ?? null)
}

export function isTimelineDirty(current: unknown, saved: string): boolean {
  return timelineSnapshot(current) !== saved
}

/** Coerce a timeline coming from the server or about to be sent to it. */
export function normalizeTimeline(value: any): any {
  if (!value) return value
  const copy = { ...value }
  copy.bgm = { ...(copy.bgm || {}) }
  copy.subtitle = { ...(copy.subtitle || {}) }
  copy.export = copy.export || {}
  copy.clips = copy.clips || []
  copy.bgm.asset_id = cleanSelection(copy.bgm.asset_id) ?? ''
  copy.subtitle.asset_id = cleanSelection(copy.subtitle.asset_id) ?? ''
  return copy
}

/** Strip the UI-only '' sentinels before a PATCH, keeping the wire format null. */
export function serializeTimeline(value: any): any {
  const copy = { ...value }
  if (copy.bgm) copy.bgm = { ...copy.bgm, asset_id: cleanSelection(copy.bgm.asset_id) }
  if (copy.subtitle) copy.subtitle = { ...copy.subtitle, asset_id: cleanSelection(copy.subtitle.asset_id) }
  return copy
}
