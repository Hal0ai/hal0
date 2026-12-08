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

/** A bounded buffer of log lines. The oldest line goes when the buffer is full. */
export function createLogBuffer(max: number): LogBuffer {
  let lines: LogLine[] = []
  return {
    push(next) {
      if (!Array.isArray(next) || next.length === 0) return
      lines = lines.concat(next)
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
