import { cloneElement, useEffect, useRef, useState, type ReactElement } from 'react'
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
    onSelect: () => void
  }[]
  trigger: ReactElement<{ onClick?: () => void; 'aria-haspopup'?: string; 'aria-expanded'?: boolean }>
}

export function Menu({ label, items, trigger }: MenuProps) {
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
        <ul className="u-menu-list" role="menu" aria-label={label}>
          {items.map((it) => (
            <li key={it.key} role="none">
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
                {it.icon ? <Icon name={it.icon} /> : null}
                {it.label}
                {it.checked ? <Icon name="ok" /> : null}
              </button>
            </li>
          ))}
        </ul>
      ) : null}
    </span>
  )
}
