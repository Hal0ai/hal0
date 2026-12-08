// A small panel that opens from a composer control: closes on Escape and on a click outside.
import { cloneElement, useEffect, useRef, useState, type ReactElement, type ReactNode } from 'react'

export interface ComposerPopoverProps {
  label: string
  trigger: ReactElement<{
    onClick?: () => void
    'aria-haspopup'?: string
    'aria-expanded'?: boolean
  }>
  /** The panel; called with a function that closes it. */
  children: (close: () => void) => ReactNode
  /** Open above the control (the composer sits at the bottom of the page). */
  className?: string
}

export function ComposerPopover({ label, trigger, children, className }: ComposerPopoverProps) {
  const [open, setOpen] = useState(false)
  const wrap = useRef<HTMLSpanElement>(null)
  useEffect(() => {
    if (!open) return
    const onKey = (e: KeyboardEvent) => {
      if (e.key === 'Escape') {
        setOpen(false)
        wrap.current?.querySelector<HTMLElement>('[aria-haspopup]')?.focus()
      }
    }
    const onDown = (e: MouseEvent) => {
      if (wrap.current && !wrap.current.contains(e.target as Node)) setOpen(false)
    }
    document.addEventListener('keydown', onKey)
    document.addEventListener('mousedown', onDown)
    return () => {
      document.removeEventListener('keydown', onKey)
      document.removeEventListener('mousedown', onDown)
    }
  }, [open])
  return (
    <span className="chat-pop-wrap" ref={wrap}>
      {cloneElement(trigger, {
        onClick: () => setOpen((o) => !o),
        'aria-haspopup': 'dialog',
        'aria-expanded': open,
      })}
      {open ? (
        <div className={`chat-pop${className ? ` ${className}` : ''}`} role="dialog" aria-label={label}>
          {children(() => setOpen(false))}
        </div>
      ) : null}
    </span>
  )
}
