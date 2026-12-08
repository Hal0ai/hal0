// Run and step times in the thread: "41 s", "6 min 52 s", "0.6 s".

/** Seconds as the run tree shows them. A run that never started has none. */
export function runTime(seconds: number): string {
  if (!Number.isFinite(seconds) || seconds < 0) return ''
  const s = Math.round(seconds)
  if (s < 60) return `${s} s`
  const m = Math.floor(s / 60)
  return `${m} min ${String(s % 60).padStart(2, '0')} s`
}

/** Milliseconds as a tool step shows them: a tenth of a second under ten seconds. */
export function stepTime(ms: number): string {
  if (!Number.isFinite(ms) || ms < 0) return ''
  const s = ms / 1000
  return s < 10 ? `${s.toFixed(1)} s` : runTime(s)
}
