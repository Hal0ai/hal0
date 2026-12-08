import { useRef, type ReactNode } from 'react'
import { createPortal } from 'react-dom'
import { CLOSE_LABEL } from './Drawer'
import { IconButton } from './IconButton'
import { useDialogFocus } from './focus'
import './Overlay.css'

export interface ModalProps {
  title: string
  open: boolean
  onClose: () => void
  children?: ReactNode
  footer?: ReactNode
}

export function Modal({ title, open, onClose, children, footer }: ModalProps) {
  const ref = useRef<HTMLDivElement>(null)
  useDialogFocus(ref, open, onClose)
  if (!open) return null
  return createPortal(
    <div className="u-scrim u-scrim-center" onMouseDown={(e) => e.target === e.currentTarget && onClose()}>
      <div className="u-modal" role="dialog" aria-modal="true" aria-label={title} ref={ref}>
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
