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
/** The reason an area gives when its read was refused for want of a session; its button signs in rather than retries. */
export const SIGN_IN_REASON = 'Sign in to see this.'
const SIGN_IN_LABEL = 'Sign in'

export function Unavailable({ reason, retry }: UnavailableProps) {
  return (
    <Banner
      tone="warn"
      title={reason}
      action={
        retry ? (
          <Button variant="ghost" size="sm" icon={reason === SIGN_IN_REASON ? undefined : 'refresh'} onClick={retry}>
            {reason === SIGN_IN_REASON ? SIGN_IN_LABEL : RETRY_LABEL}
          </Button>
        ) : undefined
      }
    />
  )
}
