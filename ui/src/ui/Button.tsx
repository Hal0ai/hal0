import type { ReactNode } from 'react'
import { Icon } from './Icon'
import type { IconName } from './icons'
import './Button.css'

export interface ButtonProps {
  variant: 'primary' | 'ghost' | 'danger'
  size?: 'sm' | 'md'
  icon?: IconName
  pending?: boolean
  disabled?: boolean
  onClick?: () => void
  children?: ReactNode
}

export function Button({ variant, size = 'md', icon, pending, disabled, onClick, children }: ButtonProps) {
  const off = Boolean(disabled || pending)
  return (
    <button
      type="button"
      className={`u-btn u-btn-${variant} u-btn-${size}`}
      disabled={off}
      aria-busy={pending ? true : undefined}
      onClick={() => {
        if (!off) onClick?.()
      }}
    >
      {icon ? <Icon name={icon} /> : null}
      {children}
    </button>
  )
}
