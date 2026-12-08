import { useState } from 'react'
import { Banner, Button, Icon } from '../../ui'
import { COPY, text } from './copy'
import { fill, type PendingChange } from './pending'

export interface ApplyBarProps {
  pending: PendingChange[]
  onApply(): Promise<void>
  onDiscard(): void
}

/** The values of a pending change, as short text. Objects are left out. */
const valueText = (v: unknown): string => {
  if (v === null || v === undefined) return ''
  if (typeof v === 'string' || typeof v === 'number' || typeof v === 'boolean') return String(v)
  return ''
}

/**
 * The bar that holds the changes that need a restart. It says what restarts and
 * how often; a change that applies at once never reaches it.
 */
export function ApplyBar({ pending, onApply, onDiscard }: ApplyBarProps) {
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState<string | null>(null)
  const waiting = pending.filter((p) => p.applyClass !== 'now')
  if (waiting.length === 0) return null

  const hal0 = waiting.some((p) => p.applyClass === 'hal0')
  const services = [...new Set(waiting.map((p) => p.service).filter((s): s is string => Boolean(s)))]
  const n = waiting.length
  const one = n === 1
  const named = services.length > 1 ? `${services.slice(0, -1).join(', ')} and ${services[services.length - 1]}` : services[0]
  const title = hal0
    ? one
      ? text('barHal0One')
      : fill(text('barHal0'), { n })
    : named
      ? one
        ? fill(text('barServiceOne'), { svc: named })
        : fill(text('barService'), { n, svc: named })
      : one
        ? text('barMixedOne')
        : fill(text('barMixed'), { n })

  const apply = async () => {
    if (busy) return
    setBusy(true)
    setError(null)
    try {
      await onApply()
    } catch (e) {
      setError(e instanceof Error && e.message ? e.message : text('applyFailed'))
    } finally {
      setBusy(false)
    }
  }

  return (
    <div className="se-bar" role="region" aria-label={COPY.label.bar}>
      <Icon name="warn" />
      <div className="se-bar-text">
        <b>{title}</b>
        <small>
          {waiting
            .map((p) => `${p.label}: ${valueText(p.value)}`)
            .join(' · ')}
        </small>
        {error ? <Banner tone="err" title={error} /> : null}
      </div>
      <Button variant="ghost" onClick={onDiscard}>
        {COPY.action.discard}
      </Button>
      <Button variant={hal0 ? 'danger' : 'primary'} pending={busy} onClick={() => void apply()}>
        {COPY.action.apply}
      </Button>
    </div>
  )
}
