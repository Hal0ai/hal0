import { useRef, type ReactNode } from 'react'
import { createPortal } from 'react-dom'
import { Icon } from './Icon'
import { IconButton } from './IconButton'
import { useDialogFocus } from './focus'
import './Overlay.css'

export interface DrawerProps {
  title: string
  open: boolean
  onClose: () => void
  children?: ReactNode
  footer?: ReactNode
  /** A mark before the title. */
  lead?: ReactNode
  /** Hover text on a small info mark after the title. */
  titleTip?: string
  /** Extra class on the panel, for an area's own look. */
  className?: string
  /** On a phone the panel rises from the bottom instead of the side. */
  sheet?: boolean
}

export const CLOSE_LABEL = 'Close'

export function Drawer({ title, open, onClose, children, footer, lead, titleTip, className, sheet }: DrawerProps) {
  const ref = useRef<HTMLDivElement>(null)
  useDialogFocus(ref, open, onClose)
  if (!open) return null
  return createPortal(
    <div className={`u-scrim${sheet ? ' u-scrim-sheet' : ''}`} onMouseDown={(e) => e.target === e.currentTarget && onClose()}>
      <div className={`u-drawer${className ? ` ${className}` : ''}`} role="dialog" aria-modal="true" aria-label={title} ref={ref}>
        <header className="u-ov-head">
          {lead}
          <h2 className="u-ov-title">{title}</h2>
          {titleTip ? (
            <span className="u-ov-info" data-tip={titleTip} tabIndex={0} role="img" aria-label={titleTip}>
              <Icon name="info" />
            </span>
          ) : null}
          <IconButton icon="close" label={CLOSE_LABEL} onClick={onClose} />
        </header>
        <div className="u-ov-body">{children}</div>
        {footer ? <footer className="u-ov-foot">{footer}</footer> : null}
      </div>
    </div>,
    document.body,
  )
}
