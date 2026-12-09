import { useEffect, useRef, type RefObject } from 'react'

const FOCUSABLE = 'a[href],button:not(:disabled),input:not(:disabled),select:not(:disabled),textarea:not(:disabled),[tabindex]:not([tabindex="-1"])'

/** Open dialogs, oldest first. Only the last one answers the keyboard. */
const layers: object[] = []

/** Trap Tab inside `ref` while `active`, close on Escape, and return focus to the opener on exit. */
export function useDialogFocus(ref: RefObject<HTMLElement | null>, active: boolean, onClose: () => void, locked = false): void {
  const closeRef = useRef(onClose)
  closeRef.current = onClose
  const lockedRef = useRef(locked)
  lockedRef.current = locked
  useEffect(() => {
    if (!active) return
    const me = {}
    layers.push(me)
    const opener = document.activeElement as HTMLElement | null
    const node = ref.current
    // Focus the first field in the body; the Close button is the fallback.
    const first = node?.querySelector('.u-ov-body')?.querySelector<HTMLElement>(FOCUSABLE) ?? node?.querySelector<HTMLElement>(FOCUSABLE)
    ;(first ?? node)?.focus()
    const onKey = (e: KeyboardEvent) => {
      if (layers[layers.length - 1] !== me) return
      if (e.key === 'Escape') {
        e.stopPropagation()
        // A pending action cannot be abandoned: Escape does nothing until it settles.
        if (!lockedRef.current) closeRef.current()
        return
      }
      if (e.key !== 'Tab' || !node) return
      const items = [...node.querySelectorAll<HTMLElement>(FOCUSABLE)]
      if (items.length === 0) {
        e.preventDefault()
        return
      }
      const head = items[0]
      const tail = items[items.length - 1]
      const at = document.activeElement
      if (e.shiftKey && (at === head || !node.contains(at))) {
        e.preventDefault()
        tail.focus()
      } else if (!e.shiftKey && (at === tail || !node.contains(at))) {
        e.preventDefault()
        head.focus()
      }
    }
    document.addEventListener('keydown', onKey, true)
    return () => {
      document.removeEventListener('keydown', onKey, true)
      layers.splice(layers.indexOf(me), 1)
      opener?.focus?.()
    }
  }, [active, ref])
}
