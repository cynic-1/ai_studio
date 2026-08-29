/**
 * Minimal focus trap for the workspace dialogs (B1).
 *
 * `role="dialog"` + `aria-modal` alone only *promise* screen readers that the
 * rest of the page is inert; keyboard users could still Tab out into the page
 * behind the scrim, and after closing, focus was dropped on the floor (the last
 * clicked element, often already re-rendered away). This helper owns both ends.
 */
const FOCUSABLE = [
  'a[href]', 'button:not([disabled])', 'input:not([disabled])',
  'textarea:not([disabled])', 'select:not([disabled])',
  '[tabindex]:not([tabindex="-1"])',
].join(',')

let releaseCurrent: (() => void) | null = null

function visibleItems(container: HTMLElement): HTMLElement[] {
  return [...container.querySelectorAll<HTMLElement>(FOCUSABLE)]
    .filter(item => !item.hasAttribute('disabled') && item.offsetParent !== null)
}

/** Focus `container`, keep Tab inside it, and hand focus back on release. */
export function trapFocus(container: HTMLElement | null) {
  releaseFocusTrap()
  if (!container) return
  const previous = document.activeElement as HTMLElement | null

  const items = visibleItems(container)
  const target = container.querySelector<HTMLElement>('[data-autofocus]') || items[0] || container
  target.focus?.()

  const onKeydown = (event: KeyboardEvent) => {
    if (event.key !== 'Tab') return
    const current = visibleItems(container)
    if (!current.length) {
      event.preventDefault()
      return
    }
    const first = current[0]
    const last = current[current.length - 1]
    const active = document.activeElement as HTMLElement | null
    const inside = !!active && container.contains(active)
    if (event.shiftKey && (!inside || active === first)) {
      event.preventDefault()
      last.focus()
    } else if (!event.shiftKey && (!inside || active === last)) {
      event.preventDefault()
      first.focus()
    }
  }
  document.addEventListener('keydown', onKeydown, true)

  releaseCurrent = () => {
    document.removeEventListener('keydown', onKeydown, true)
    releaseCurrent = null
    // Only give the focus back if the dialog is really gone; the trap is
    // re-armed when another dialog takes its place.
    if (previous && !previous.closest('[role="dialog"]') && document.contains(previous)) {
      previous.focus?.()
    }
  }
}

export function releaseFocusTrap() {
  if (releaseCurrent) releaseCurrent()
}
