import { useRef } from 'react'
import { createPortal } from 'react-dom'
import { Frame, CLOSE_LABEL, type FrameProps } from './OverlayFrame'
import { useDialogFocus } from './focus'
import './Overlay.css'

export { CLOSE_LABEL }

export interface DrawerProps extends FrameProps {
  open: boolean
  /** 600 wide instead of 460. */
  wide?: boolean
  /** Extra class on the panel, for an area's own look. */
  className?: string
  /** On a phone, a bottom sheet instead of a full screen. */
  sheet?: boolean
}

export function Drawer({ open, wide, className, sheet, ...frame }: DrawerProps) {
  const ref = useRef<HTMLDivElement>(null)
  const locked = Boolean(frame.pending)
  useDialogFocus(ref, open, frame.onClose, locked)
  if (!open) return null
  const close = () => {
    if (!locked) frame.onClose()
  }
  return createPortal(
    <div className={`u-scrim${sheet ? ' u-scrim-sheet' : ''}`} onMouseDown={(e) => e.target === e.currentTarget && close()}>
      <div
        className={`u-drawer${wide ? ' u-drawer-wide' : ''}${className ? ` ${className}` : ''}`}
        role="dialog"
        aria-modal="true"
        aria-label={frame.title}
        aria-busy={locked ? true : undefined}
        ref={ref}
      >
        <Frame {...frame} onClose={close} />
      </div>
    </div>,
    document.body,
  )
}
