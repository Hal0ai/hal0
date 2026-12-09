// The crash-loop breaker chip (#4630). Wording ported from the 1.9 slot-status helper.

export interface BreakerView {
  state: 'backoff' | 'parked' | 'half-open'
  failures: number
  /** Seconds to the next automatic try, as of the snapshot. */
  retryAfterS: number
  /** The decisive line the manager pulled from the slot's log when the load died. */
  crashLine: string | null
}

export interface BreakerChip {
  tone: 'warn' | 'err' | 'neutral'
  label: string
  tooltip: string
}

// One readable line, not a log dump.
const CRASH_LINE_MAX = 160

function crashSuffix(line: string | null): string {
  const one = (line ?? '').trim()
  if (!one) return ''
  return ` Last crash: ${one.length > CRASH_LINE_MAX ? `${one.slice(0, CRASH_LINE_MAX - 1)}…` : one}`
}

/** The chip for a slot whose breaker is not closed. `elapsedS` is the time since the snapshot; the countdown stops at 0. */
export function breakerChip(b: BreakerView | null, elapsedS = 0): BreakerChip | null {
  if (!b) return null
  const failTxt = b.failures === 1 ? '1 failure' : `${b.failures} failures`
  const remaining = Math.max(0, Math.round(b.retryAfterS - elapsedS))
  const crash = crashSuffix(b.crashLine)
  switch (b.state) {
    case 'backoff':
      return { tone: 'warn', label: `retry in ${remaining}s`, tooltip: `Crash-loop breaker: the last load failed (${failTxt} in a row). Next automatic retry in ${remaining}s.${crash}` }
    case 'parked':
      return { tone: 'err', label: `parked · ${failTxt}`, tooltip: `Crash-loop breaker: parked after ${failTxt} — the slot is deliberately refusing loads. Next automatic trial in ${remaining}s; a manual Start/Restart attempts a load immediately.${crash}` }
    case 'half-open':
      return { tone: 'neutral', label: 'trial pending', tooltip: `Crash-loop breaker half-open: the next load request runs a single trial. Success closes the breaker; failure parks it again.${crash}` }
    default:
      return null
  }
}
