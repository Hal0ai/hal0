import { useQueryClient } from '@tanstack/react-query'
import { CopyButton, Banner } from '../../ui'
import { COPY } from './copy'
import './agents.css'

/** The key of an install, with the backend's warning. It lives in the caller's state and nowhere else. */
export function KeyShown({ value, warning }: { value: string; warning: string }) {
  return (
    <div className="agents-key">
      <Banner tone="warn" title={warning || String(COPY.text.keyShown)} />
      <div className="agents-command-row">
        <code className="agents-command mono">{value}</code>
        <CopyButton value={value} label={COPY.action.copy} />
      </div>
    </div>
  )
}

/**
 * The mutation cache keeps a finished mutation's result for a while. A result that holds a key must not
 * rest there, so the caller drops it as soon as it has the key in hand.
 */
export function useDropKeyResults(): () => void {
  const qc = useQueryClient()
  return () => {
    const cache = qc.getMutationCache()
    for (const m of cache.getAll()) {
      if (m.state.data && typeof m.state.data === 'object' && 'key' in m.state.data) cache.remove(m)
    }
  }
}
