// What the extraction slot's throughput check and the retain chunk check say, read from
// `GET /api/memory/graph/status`. Ported from 1.9 (settings/pages/data/extractionThroughput.js).
//
// hal0-api measures whether the extraction slot can finish one extraction inside the engine's time limit
// (`throughput`: verdict `ok`, `too_slow` or `unknown`, and the one sentence to show) and audits whether
// `extraction_max_tokens` clears every failing bank's retain chunk size (`chunk_check`: verdict `warn`
// when a too-large chunk silently fails every retain, #3215).

export interface ExtractionNote {
  tone: 'ok' | 'warn' | 'info'
  text: string
}

/** The cached throughput sentence, or null when there is nothing to say (no measurement, or an upstream model is in play). */
export function throughputNote(status: unknown): ExtractionNote | null {
  const s = (status ?? {}) as { throughput?: { verdict?: string; message?: unknown }; target?: { kind?: string }; extraction_model?: unknown }
  const tp = s.throughput
  if (!tp || typeof tp.message !== 'string' || tp.message.trim() === '') return null
  if (s.target?.kind === 'upstream' || s.extraction_model) return null
  return { tone: tp.verdict === 'too_slow' ? 'warn' : tp.verdict === 'ok' ? 'ok' : 'info', text: tp.message }
}

/** One sentence per bank with failed operations, largest first, so the failing bank is named rather than only summed. */
export function bankFailureNotes(status: unknown): string[] {
  const raw = (status as { failed_by_bank?: unknown } | null)?.failed_by_bank
  if (!raw || typeof raw !== 'object' || Array.isArray(raw)) return []
  return Object.entries(raw as Record<string, unknown>)
    .filter((e): e is [string, number] => typeof e[1] === 'number' && Number.isFinite(e[1]) && e[1] > 0)
    .sort((a, b) => b[1] - a[1] || a[0].localeCompare(b[0]))
    .map(([bank, n]) => `Bank "${bank}" has ${n} failed operation${n === 1 ? '' : 's'}.`)
}

/** Why the failing banks fail, when the extraction cap is the reason. Only a `warn` verdict with a message counts. */
export function chunkCheckNote(status: unknown): string | null {
  const check = (status as { chunk_check?: { verdict?: string; message?: unknown } } | null)?.chunk_check
  if (!check || typeof check !== 'object' || check.verdict !== 'warn') return null
  return typeof check.message === 'string' && check.message ? check.message : null
}

/** Everything the notes show, in order: the cause first, then the banks, then the measurement. */
export function extractionNotes(status: unknown): { cause: string | null; banks: string[]; throughput: ExtractionNote | null } {
  const banks = bankFailureNotes(status)
  return { cause: banks.length > 0 ? chunkCheckNote(status) : null, banks, throughput: throughputNote(status) }
}
