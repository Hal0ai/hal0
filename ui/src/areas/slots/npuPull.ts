// Download a model and wait for it (#4628): the FLM lane writes the picked chat model only once it is
// on disk. POST /api/models/{id}/pull starts it, GET /api/models/{id}/pull/status is polled.
import { api } from '../../api/client'
import { ROUTES } from './rows'

const POLL_MS = 1000

interface PullStatus {
  state?: string
  bytes_downloaded?: number
  bytes_total?: number
  error?: string | null
}

export interface PullProgress {
  pct: number | null
  done: number
  total: number
}

/** Resolves when the pull completes; rejects with the job's own words when it fails or is cancelled. */
export async function pullAndWait(tag: string, onProgress: (p: PullProgress) => void, aborted: () => boolean = () => false): Promise<void> {
  await api(ROUTES.modelPull(tag), { method: 'POST' })
  for (;;) {
    await new Promise((r) => setTimeout(r, POLL_MS))
    if (aborted()) throw new Error('aborted')
    const s = await api<PullStatus>(`${ROUTES.modelPull(tag)}/status`)
    const total = s.bytes_total ?? 0
    const done = s.bytes_downloaded ?? 0
    onProgress({ pct: total > 0 ? Math.min(100, (done / total) * 100) : null, done, total })
    const state = (s.state ?? '').toLowerCase()
    if (state === 'completed' || state === 'done') return
    if (state === 'failed' || state === 'cancelled' || state === 'canceled') throw new Error(s.error || state)
  }
}
