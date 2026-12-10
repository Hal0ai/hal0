// The memory-fit verdict sentences (#4626). Wording ported from the 1.9 feasibility copy;
// the numbers come from the server's `/api/models/feasibility` rows.
import type { FeasibilityResult } from '../../api/hooks/useModelsFeasibility'

export interface FeasibilityHint {
  tone: 'ok' | 'warn' | 'err' | null
  text: string
}

const gb = (mb: number | null | undefined) => Math.round((mb ?? 0) / 1024)

/** One result row to a sentence. `unknown` (and a slot already loaded) says nothing: a missing signal is not an error. */
export function feasibilityHint(row: Pick<FeasibilityResult, 'verdict' | 'needed_mb' | 'gtt_free_mb' | 'gtt_total_mb'> | { verdict: string; needed_mb: number; gtt_free_mb: number | null; gtt_total_mb: number | null }): FeasibilityHint {
  const needed = gb(row.needed_mb)
  const free = gb(row.gtt_free_mb)
  const total = gb(row.gtt_total_mb)
  switch (row.verdict) {
    case 'fits':
      return { tone: 'ok', text: `✓ model + ceiling ≈ ${needed} GB · ${free} GB GTT free — fits` }
    case 'tight':
      return { tone: 'warn', text: `◐ ≈ ${needed} GB needed · ${free} GB GTT free — tight. May load with swap pressure; lower the ceiling or free another slot.` }
    case 'exceeds':
      return { tone: 'err', text: `○ ≈ ${needed} GB needed · exceeds ${free} GB free — will likely fail to load. Saves anyway; the slot will report the failure.` }
    case 'exceeds_total':
      return { tone: 'err', text: `○ ≈ ${needed} GB needed · exceeds ${total} GB total GTT — will likely fail to load. Saves anyway; the slot will report the failure.` }
    default:
      return { tone: null, text: '' }
  }
}
