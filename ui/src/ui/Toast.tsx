import { useEffect } from 'react'
import { createPortal } from 'react-dom'
import { Button } from './Button'
import { toast, useToastStore, type ToastItem } from './toastStore'
import './Toast.css'

export { toast }
export const UNDO_LABEL = 'Undo'
const TOAST_MS = 5000

function ToastRow({ item }: { item: ToastItem }) {
  const dismiss = useToastStore((s) => s.dismiss)
  useEffect(() => {
    const t = setTimeout(() => dismiss(item.id), TOAST_MS)
    return () => clearTimeout(t)
  }, [item.id, dismiss])
  return (
    <div className="u-toast" role="status">
      <span>{item.text}</span>
      {item.undo ? (
        <Button
          variant="ghost"
          size="sm"
          onClick={() => {
            const undo = item.undo
            dismiss(item.id)
            undo?.()
          }}
        >
          {UNDO_LABEL}
        </Button>
      ) : null}
    </div>
  )
}

/** Mount once in the shell. */
export function ToastHost() {
  const items = useToastStore((s) => s.items)
  if (items.length === 0) return null
  return createPortal(
    <div className="u-toasts" aria-live="polite">
      {items.map((t) => (
        <ToastRow key={t.id} item={t} />
      ))}
    </div>,
    document.body,
  )
}
