import { useRef, type ReactNode } from 'react'
import { createPortal } from 'react-dom'
import { IconButton } from './IconButton'
import { useDialogFocus } from './focus'
import './Overlay.css'

export interface DrawerProps {
  title: string
  open: boolean
  onClose: () => void
  children?: ReactNode
  footer?: ReactNode
}

export const CLOSE_LABEL = 'Close'

export function Drawer({ title, open, onClose, children, footer }: DrawerProps) {
  const ref = useRef<HTMLDivElement>(null)
  useDialogFocus(ref, open, onClose)
  if (!open) return null
  return createPortal(
    <div className="u-scrim" onMouseDown={(e) => e.target === e.currentTarget && onClose()}>
      <div className="u-drawer" role="dialog" aria-modal="true" aria-label={title} ref={ref}>
        <header className="u-ov-head">
          <h2 className="u-ov-title">{title}</h2>
          <IconButton icon="close" label={CLOSE_LABEL} onClick={onClose} />
        </header>
        <div className="u-ov-body">{children}</div>
        {footer ? <footer className="u-ov-foot">{footer}</footer> : null}
      </div>
    </div>,
    document.body,
  )
}
