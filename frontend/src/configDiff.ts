/**
 * Personal config profiles must stay *patches*.
 *
 * Submitting the whole effective config used to copy every inherited system
 * default into the user's own profile, so a later system-wide change could never
 * reach that user (nor any project seeded from their snapshot). Diffing first and
 * PUTting with `merge: true` keeps the profile minimal.
 */
export function diffConfig(before: unknown, after: unknown): Record<string, any> {
  const out: Record<string, any> = {}
  if (!after || typeof after !== 'object' || Array.isArray(after)) return out
  const source = after as Record<string, any>
  const previousAll = (before && typeof before === 'object' && !Array.isArray(before))
    ? before as Record<string, any>
    : {}
  for (const key of Object.keys(source)) {
    const previous = previousAll[key]
    const next = source[key]
    const bothObjects = next && typeof next === 'object' && !Array.isArray(next)
      && previous && typeof previous === 'object' && !Array.isArray(previous)
    if (bothObjects) {
      const nested = diffConfig(previous, next)
      if (Object.keys(nested).length) out[key] = nested
    } else if (JSON.stringify(previous) !== JSON.stringify(next)) {
      out[key] = next
    }
  }
  return out
}

export function hasChanges(patch: Record<string, any>): boolean {
  return Object.keys(patch).length > 0
}
