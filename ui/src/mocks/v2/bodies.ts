// The mocks refuse a body the real route refuses. real-bodies.json is written by
// tests/ui_contracts/test_v2_bodies.py from the real route models.
import bodies from '../../api/v2/real-bodies.json' with { type: 'json' }

type Row = { method: string; path: string; served: boolean; model?: string | null; fields?: string[]; required?: string[]; forbid_extra?: boolean }

const rows = (bodies.rows as Row[]).map((r) => ({ ...r, re: new RegExp(`^${r.path.replace(/\{[^}]+\}/g, '[^/]+')}$`) }))

/** The row for a request, or undefined when the box has no body contract for it. */
export function bodyRow(method: string, pathname: string): Row | undefined {
  return rows.find((r) => r.method === method && r.re.test(pathname))
}

/** What the real route would say about this body; an empty list means it takes it. */
export function bodyProblems(method: string, pathname: string, body: unknown): string[] {
  const row = bodyRow(method, pathname)
  if (!row || !row.served || !row.model) return []
  if (body === null || typeof body !== 'object' || Array.isArray(body)) return [`${row.model}: the body must be an object`]
  const keys = Object.keys(body)
  const missing = (row.required ?? []).filter((k) => !keys.includes(k)).map((k) => `${row.model}.${k}: required`)
  const extra = row.forbid_extra ? keys.filter((k) => !(row.fields ?? []).includes(k)).map((k) => `${row.model}.${k}: not a field`) : []
  return [...missing, ...extra]
}
