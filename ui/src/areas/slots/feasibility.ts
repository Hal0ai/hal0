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

const MB = 1024 * 1024

/**
 * The same sentences for a file whose size is all that is known (a catalog row, a quantisation
 * not yet pulled). The cuts are the route's: over the pool is `exceeds_total`, over what is free
 * `exceeds`, within 10% of free `tight`. No pool figure, or no size, says nothing.
 */
export function fitSentence(bytes: number | null | undefined, freeBytes: number, totalBytes?: number): FeasibilityHint {
  if (!bytes || bytes <= 0 || freeBytes <= 0) return { tone: null, text: '' }
  const needed = bytes / MB
  const free = freeBytes / MB
  const total = totalBytes && totalBytes > 0 ? totalBytes / MB : null
  const verdict = total !== null && needed > total ? 'exceeds_total' : needed > free ? 'exceeds' : needed > 0.9 * free ? 'tight' : 'fits'
  return feasibilityHint({ verdict, needed_mb: needed, gtt_free_mb: free, gtt_total_mb: total })
}
