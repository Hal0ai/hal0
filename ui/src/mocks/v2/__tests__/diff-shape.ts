const kind = (v: unknown): string => (v === null ? 'null' : Array.isArray(v) ? 'list' : typeof v === 'object' ? 'object' : typeof v)

/** Differences between a recorded shape and a mock answer. `null` recorded means any kind; an empty
 *  recorded list or object says nothing about what is inside. At the top of the answer the keys must be
 *  the same (that is where a wrapped list is told from a bare one); deeper, a key both have must agree in kind,
 *  since an empty box records only the fields it has. */
export function diffShape(recorded: unknown, got: unknown, at = '$', optional: string[] = []): string[] {
  if (recorded === 'null') return []
  const want = Array.isArray(recorded) ? 'list' : typeof recorded === 'object' ? 'object' : (recorded as string)
  if (kind(got) !== want) return [`${at}: real answer is ${want}, mock gives ${kind(got)}`]
  if (want === 'list') {
    const r = recorded as unknown[]
    return r.length === 0 ? [] : (got as unknown[]).flatMap((item, i) => (i < 3 ? diffShape(r[0], item, `${at}[${i}]`) : []))
  }
  if (want === 'object') {
    const r = recorded as Record<string, unknown>
    const g = got as Record<string, unknown>
    if (Object.keys(r).length === 0) return []
    const extra = at === '$' ? Object.keys(g).filter((k) => !(k in r) && !optional.includes(k)).map((k) => `${at}.${k}: the real answer has no such key`) : []
    const nested = Object.keys(r).flatMap((k) => (k in g ? diffShape(r[k], g[k], `${at}.${k}`) : []))
    return [...extra, ...nested]
  }
  return []
}

