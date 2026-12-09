import type { KeyboardEvent, ReactNode } from 'react'
import { Icon } from './Icon'
import { IconButton } from './IconButton'
import './Overlay.css'

/** What a modal and a drawer share: header, notice zone, sectioned body, sticky footer. */
export interface FrameProps {
  title: string
  /** One line under the title saying what the dialog is for. */
  purpose?: string
  /** A mark before the title. */
  lead?: ReactNode
  /** Hover text on a small info mark after the title. */
  titleTip?: string
  /** The notice zone above the body: a failure, a warning, a busy line or a result. Hidden when empty. */
  notice?: ReactNode
  /** The primary action and Cancel, at the right of the footer. */
  footer?: ReactNode
  /** A destructive action, set apart on the left of the footer. */
  danger?: ReactNode
  /** One line in the footer: why the primary cannot run, or what it will do. */
  why?: ReactNode
  /** The action is running: the form and the footer lock, and Close does nothing. */
  pending?: boolean
  onClose: () => void
  /** Enter in a text field submits. Leave unset for a delete. */
  onSubmit?: () => void
  children?: ReactNode
}

export const CLOSE_LABEL = 'Close'

export function Frame({ title, purpose, lead, titleTip, notice, footer, danger, why, pending, onClose, onSubmit, children }: FrameProps) {
  const onKeyDown = (e: KeyboardEvent<HTMLElement>) => {
    if (e.key !== 'Enter' || !onSubmit || pending || e.defaultPrevented) return
    const t = e.target as HTMLElement
    if (t.tagName !== 'INPUT') return
    const type = (t as HTMLInputElement).type
    if (type === 'checkbox' || type === 'radio' || type === 'button' || type === 'file') return
    e.preventDefault()
    onSubmit()
  }
  const hasFoot = Boolean(footer || danger || why)
  return (
    <div className="u-ov-frame" onKeyDown={onKeyDown}>
      <header className="u-ov-head">
        {lead}
        <div className="u-ov-ht">
          <div className="u-ov-titlerow">
            <h2 className="u-ov-title">{title}</h2>
            {titleTip ? (
              <span className="u-ov-info" data-tip={titleTip} tabIndex={0} role="img" aria-label={titleTip}>
                <Icon name="info" />
              </span>
            ) : null}
          </div>
          {purpose ? <p className="u-ov-purpose">{purpose}</p> : null}
        </div>
        <span className="u-ov-close">
          <IconButton icon="close" label={CLOSE_LABEL} onClick={onClose} disabledReason={pending ? 'Wait for it to finish' : undefined} />
        </span>
      </header>
      {notice ? <div className="u-ov-notice">{notice}</div> : null}
      <div className="u-ov-body">
        <fieldset className="u-ov-fs" disabled={pending}>
          {children}
        </fieldset>
      </div>
      {hasFoot ? (
        <footer className="u-ov-foot">
          {danger ? <fieldset className="u-ov-acts u-ov-danger" disabled={pending}>{danger}</fieldset> : null}
          <span className="u-ov-why">{why}</span>
          {footer ? <fieldset className="u-ov-acts" disabled={pending}>{footer}</fieldset> : null}
        </footer>
      ) : null}
    </div>
  )
}

/** A body section with a short heading. */
export function Section({ title, aside, children }: { title?: string; aside?: ReactNode; children?: ReactNode }) {
  return (
    <section className="u-ov-sec">
      {title ? (
        <h3 className="u-ov-sh">
          <span>{title}</span>
          {aside ? <span className="u-ov-aside">{aside}</span> : null}
        </h3>
      ) : null}
      {children}
    </section>
  )
}

/** Two columns on a wide screen, one below the phone breakpoint. */
export function Columns({ children }: { children?: ReactNode }) {
  return <div className="u-ov-cols">{children}</div>
}
