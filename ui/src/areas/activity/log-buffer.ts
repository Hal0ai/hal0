export type LogLevel = 'debug' | 'info' | 'warn' | 'error'

export interface LogLine {
  ts: string
  level: LogLevel
  source: string
  text: string
}

export interface LogBuffer {
  push(lines: LogLine[]): void
  view(filter: { level?: string; q?: string }): LogLine[]
  size(): number
}

const lineKey = (l: LogLine): string => `${l.ts}\u0000${l.source}\u0000${l.level}\u0000${l.text}`

/**
 * A bounded buffer of log lines. The oldest line goes when the buffer is full. A line the buffer
 * already holds is not added again: the history fetch and the live stream's replayed tail overlap,
 * and each line must show once (#4573).
 */
export function createLogBuffer(max: number): LogBuffer {
  let lines: LogLine[] = []
  return {
    push(next) {
      if (!Array.isArray(next) || next.length === 0) return
      const seen = new Set(lines.map(lineKey))
      const fresh: LogLine[] = []
      for (const l of next) {
        const k = lineKey(l)
        if (seen.has(k)) continue
        seen.add(k)
        fresh.push(l)
      }
      if (fresh.length === 0) return
      lines = lines.concat(fresh)
      if (lines.length > max) lines = lines.slice(lines.length - max)
    },
    view(filter) {
      const q = String(filter.q ?? '').trim().toLowerCase()
      return lines.filter((l) => {
        if (filter.level && l.level !== filter.level) return false
        if (q && !l.text.toLowerCase().includes(q)) return false
        return true
      })
    },
    size() {
      return lines.length
    },
  }
}

/** The download of the lines the filters left. */
export function buildLogExport(lines: LogLine[]): string {
  return lines.map((l) => `${l.ts} ${l.level} ${l.source} ${l.text}`).join('\n')
}

export const LOG_RANGES = ['5m', '1h', '6h', '24h'] as const
export type LogRange = (typeof LOG_RANGES)[number]

/** How far back the pane shows; the default is the last hour. */
export function logRange(value: string | undefined): LogRange {
  return (LOG_RANGES as readonly string[]).includes(value ?? '') ? (value as LogRange) : '1h'
}

const LOG_RANGE_MS: Record<LogRange, number> = { '5m': 300_000, '1h': 3_600_000, '6h': 21_600_000, '24h': 86_400_000 }

/** True when the line falls in the range; a time that does not parse stays in. */
export function lineInRange(ts: string, range: LogRange, now: Date): boolean {
  const t = Date.parse(ts)
  return !Number.isFinite(t) || now.getTime() - t <= LOG_RANGE_MS[range]
}

/** HH:MM:SS of a line, or the raw text when it is not a time. */
export function shortTime(ts: string): string {
  const t = Date.parse(ts)
  if (!Number.isFinite(t)) return ts
  return new Date(t).toLocaleTimeString([], { hour12: false })
}
