import { cloneElement, useEffect, useRef, useState, type ReactElement, type ReactNode } from 'react'
import { Icon } from './Icon'
import type { IconName } from './icons'
import './Menu.css'

export interface MenuProps {
  label: string
  items: {
    key: string
    label: string
    icon?: IconName
    danger?: boolean
    disabled?: boolean
    tip?: string
    /** A radio row: the one that is on shows a tick. */
    checked?: boolean
    /** A small title and a rule above this row, to start a group. */
    heading?: string
    /** A second line under the label, in the mono face. */
    sub?: string
    /** Replaces the icon at the left: a mark, a tile. */
    lead?: ReactNode
    /** Sits at the right edge, before the tick. */
    trail?: ReactNode
    /** A plain rule above this row, without a title. */
    rule?: boolean
    onSelect: () => void
  }[]
  trigger: ReactElement<{ onClick?: () => void; 'aria-haspopup'?: string; 'aria-expanded'?: boolean }>
  /** A small title above the first row, with an optional aside at its right. */
  title?: string
  titleAside?: string
  /** Opens above the trigger and from its left edge, for a control that sits at the bottom of a page. */
  up?: boolean
  /** Opens from the left edge of the trigger. */
  start?: boolean
  /** Extra class on the list, for an area's own look. */
  className?: string
}

export function Menu({ label, items, trigger, title, titleAside, up, start, className }: MenuProps) {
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
      if (!wrap.current?.contains(e.target as Node)) setOpen(false)
    }
    document.addEventListener('keydown', onKey)
    document.addEventListener('mousedown', onDown)
    return () => {
      document.removeEventListener('keydown', onKey)
      document.removeEventListener('mousedown', onDown)
    }
  }, [open])
  useEffect(() => {
    if (open) wrap.current?.querySelector<HTMLElement>('[role^=menuitem]:not(:disabled)')?.focus()
  }, [open])
  return (
    <span className="u-menu" ref={wrap}>
      {cloneElement(trigger, { onClick: () => setOpen((o) => !o), 'aria-haspopup': 'menu', 'aria-expanded': open })}
      {open ? (
        <ul
          className={`u-menu-list${up ? ' u-menu-up' : ''}${up || start ? ' u-menu-start' : ''}${className ? ` ${className}` : ''}`}
          role="menu"
          aria-label={label}
        >
          {title ? (
            <li role="none" className="u-menu-title">
              <span>{title}</span>
              {titleAside ? <span className="u-menu-aside">{titleAside}</span> : null}
            </li>
          ) : null}
          {items.map((it) => (
            <li key={it.key} role="none">
              {it.rule ? <div className="u-menu-rule" /> : null}
              {it.heading ? <div className="u-menu-heading">{it.heading}</div> : null}
              <button
                type="button"
                role={it.checked === undefined ? 'menuitem' : 'menuitemradio'}
                aria-checked={it.checked}
                className={`u-menu-item${it.danger ? ' u-menu-danger' : ''}`}
                disabled={it.disabled}
                data-tip={it.tip}
                onClick={() => {
                  if (it.disabled) return
                  setOpen(false)
                  it.onSelect()
                }}
              >
                {it.lead ?? (it.icon ? <Icon name={it.icon} /> : null)}
                {it.sub ? (
                  <span className="u-menu-x">
                    <b>{it.label}</b>
                    <span className="u-menu-sub">{it.sub}</span>
                  </span>
                ) : (
                  it.label
                )}
                {it.trail}
                {it.checked ? <Icon name="ok" /> : null}
              </button>
            </li>
          ))}
        </ul>
      ) : null}
    </span>
  )
}
