import type { ReactNode } from 'react'
import './Chip.css'

export interface ChipProps {
  tone?: 'ok' | 'warn' | 'err' | 'accent' | 'mem'
  tip?: string
  children?: ReactNode
}

export function Chip({ tone, tip, children }: ChipProps) {
  return (
    <span className={`u-chip${tone ? ` u-chip-${tone}` : ''}`} data-tip={tip} tabIndex={tip ? 0 : undefined}>
      {children}
    </span>
  )
}
