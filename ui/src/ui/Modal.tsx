import { useRef } from 'react'
import { createPortal } from 'react-dom'
import { Frame, CLOSE_LABEL, type FrameProps } from './OverlayFrame'
import { useDialogFocus } from './focus'
import './Overlay.css'

export { CLOSE_LABEL }

export interface ModalProps extends Omit<FrameProps, 'lead' | 'titleTip'> {
  open: boolean
  /** small 440 (a confirmation), standard 560 (a short form), wide 780 (two columns or a list). */
  size?: 'sm' | 'md' | 'lg'
}

export function Modal({ open, size = 'md', ...frame }: ModalProps) {
  const ref = useRef<HTMLDivElement>(null)
  const locked = Boolean(frame.pending)
  useDialogFocus(ref, open, frame.onClose, locked)
  if (!open) return null
  const close = () => {
    if (!locked) frame.onClose()
  }
  return createPortal(
    <div className="u-scrim u-scrim-center" onMouseDown={(e) => e.target === e.currentTarget && close()}>
      <div className={`u-modal u-modal-${size}`} role="dialog" aria-modal="true" aria-label={frame.title} aria-busy={locked ? true : undefined} ref={ref}>
        <Frame {...frame} onClose={close} />
      </div>
    </div>,
    document.body,
  )
}
