import type { ReactNode } from 'react'
import { Banner } from './Banner'
import { Button } from './Button'
import './EmptyState.css'

export interface EmptyStateProps {
  title: string
  action?: ReactNode
}

export function EmptyState({ title, action }: EmptyStateProps) {
  return (
    <div className="u-empty">
      <span>{title}</span>
      {action}
    </div>
  )
}

export interface UnavailableProps {
  reason: string
  retry?: () => void
}

export const RETRY_LABEL = 'Retry'

export function Unavailable({ reason, retry }: UnavailableProps) {
  return (
    <Banner
      tone="warn"
      title={reason}
      action={
        retry ? (
          <Button variant="ghost" size="sm" icon="refresh" onClick={retry}>
            {RETRY_LABEL}
          </Button>
        ) : undefined
      }
    />
  )
}
