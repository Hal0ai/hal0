// Memory's own models: which settings keys the reranker and the decision model take, and how a form
// becomes the small partial a save sends. Ported from the 1.9 Memory models panel (memoryModels.ts).
//
// The allowed provider values mirror the validators in src/hal0/config/schema.py (RERANKER_PROVIDERS and
// the decision provider check). `[memory.models].embeddings_*` is deliberately absent: the embedder
// changes only through `hal0 memory embedder switch` (ADR-0058).

export const RERANKER_PROVIDERS = ['local', 'litellm', 'tei', 'rrf'] as const
export const DECISION_PROVIDERS = ['off', 'local', 'hindsight-cloud'] as const
export const DECISION_INSTALL_COMMAND = 'sudo hal0 memory decision install'

const RM = 'memory.models.'
const DC = 'memory.decision.'

export const RERANKER_PROVIDER_KEY = `${RM}reranker_provider`
export const DECISION_PROVIDER_KEY = `${DC}provider`
export const RERANKER_MODEL_KEY = `${RM}reranker_model`
export const RERANKER_CANDIDATES_KEY = `${RM}reranker_max_candidates`
export const RERANKER_URL_KEY = `${RM}reranker_base_url`
export const RERANKER_API_MODEL_KEY = `${RM}reranker_api_model`

export interface ModelKey {
  key: string
  kind: 'string' | 'integer'
}

export const RERANKER_KEYS: ModelKey[] = [
  { key: RERANKER_PROVIDER_KEY, kind: 'string' },
  { key: RERANKER_MODEL_KEY, kind: 'string' },
  { key: RERANKER_CANDIDATES_KEY, kind: 'integer' },
  { key: RERANKER_URL_KEY, kind: 'string' },
  { key: RERANKER_API_MODEL_KEY, kind: 'string' },
]

export const DECISION_KEYS: ModelKey[] = [{ key: DECISION_PROVIDER_KEY, kind: 'string' }]

export type Buffer = Record<string, string>

export const getIn = (obj: unknown, dotKey: string): unknown =>
  dotKey.split('.').reduce<unknown>((o, k) => (o == null ? undefined : (o as Record<string, unknown>)[k]), obj)

/** `{a: {b: v}}` for `a.b`, merged into `into`. */
function setIn(into: Record<string, unknown>, dotKey: string, value: unknown): void {
  const parts = dotKey.split('.')
  let node = into
  for (const p of parts.slice(0, -1)) {
    node[p] = (node[p] as Record<string, unknown>) ?? {}
    node = node[p] as Record<string, unknown>
  }
  node[parts[parts.length - 1]] = value
}

/** The value a field shows: what was typed, else what is saved. */
export function shown(buf: Buffer, live: unknown, key: string): string {
  if (key in buf) return buf[key]
  const v = getIn(live, key)
  return v === null || v === undefined ? '' : String(v)
}

/** The provider in force: the chosen one, else the saved one, else `fallback`. */
export function effective(buf: Buffer, live: unknown, key: string, fallback: string): string {
  const v = shown(buf, live, key)
  return v || fallback
}

export type Coerced = { ok: true; value: string | number | null } | { ok: false; message: string }

export function coerce(key: ModelKey, raw: string): Coerced {
  const s = raw.trim()
  if (key.kind === 'integer') {
    if (s === '') return { ok: true, value: null }
    if (!/^\d+$/.test(s)) return { ok: false, message: 'Whole numbers only.' }
    return { ok: true, value: parseInt(s, 10) }
  }
  return { ok: true, value: s === '' ? null : s }
}

export interface FormState {
  /** Keys whose typed value differs from the saved one. */
  dirty: string[]
  invalid: Record<string, string>
  /** The partial a save sends: only the dirty keys. */
  patch: Record<string, unknown>
}

/** Diff the typed values against the live settings. Only the keys on screen count. */
export function formState(keys: ModelKey[], buf: Buffer, live: unknown): FormState {
  const dirty: string[] = []
  const invalid: Record<string, string> = {}
  const patch: Record<string, unknown> = {}
  for (const k of keys) {
    if (!(k.key in buf)) continue
    const r = coerce(k, buf[k.key])
    if (!r.ok) {
      dirty.push(k.key)
      invalid[k.key] = r.message
      continue
    }
    const cur = getIn(live, k.key)
    if (r.value === (cur === undefined ? null : cur)) continue
    dirty.push(k.key)
    setIn(patch, k.key, r.value)
  }
  return { dirty, invalid, patch }
}

/** The keys a reranker form owns for a provider: the remote ones only where that provider needs them. */
export function rerankerKeys(provider: string): ModelKey[] {
  const base = [RERANKER_PROVIDER_KEY, RERANKER_MODEL_KEY, RERANKER_CANDIDATES_KEY]
  const remote = provider === 'litellm' ? [RERANKER_URL_KEY, RERANKER_API_MODEL_KEY] : provider === 'tei' ? [RERANKER_URL_KEY] : []
  return RERANKER_KEYS.filter((k) => [...base, ...remote].includes(k.key))
}

/** What a remote reranker still needs before a save can work: the endpoint, and for litellm the model id. */
export function remoteMissing(provider: string, buf: Buffer, live: unknown): Record<string, string> {
  const out: Record<string, string> = {}
  if (provider !== 'litellm' && provider !== 'tei') return out
  if (!shown(buf, live, RERANKER_URL_KEY).trim()) out[RERANKER_URL_KEY] = 'The endpoint is required for this provider.'
  if (provider === 'litellm' && !shown(buf, live, RERANKER_API_MODEL_KEY).trim()) out[RERANKER_API_MODEL_KEY] = 'The model id is required for litellm.'
  return out
}

/**
 * Per-field messages from a rejected save (`code: "config.invalid"`, details `{field_path: message}`),
 * keyed by the dotted keys the form owns. A path the form does not own is returned under `other`.
 */
export function saveErrors(error: unknown, owned: string[]): { fields: Record<string, string>; other: string[]; message: string } {
  const e = error as { code?: string; message?: string; details?: Record<string, unknown> } | null
  const fields: Record<string, string> = {}
  const other: string[] = []
  if (e?.code === 'config.invalid' && e.details) {
    for (const [path, msg] of Object.entries(e.details)) {
      const hit = owned.find((k) => path === k || path.endsWith(`.${k}`) || k.endsWith(`.${path}`))
      if (hit) fields[hit] = String(msg)
      else other.push(`${path}: ${String(msg)}`)
    }
  }
  return { fields, other, message: e?.message || 'see logs' }
}

/** What the models read says about the decision server. */
export interface DecisionStatus {
  provider: string
  reachable: boolean
  installed: boolean
  unitActive: boolean | null
}

/**
 * The one line of status for the decision server, or null when it needs no words (provider not local).
 * Worded to stay true whether or not the read carries `installed` and `unit_active`.
 */
export function decisionServerNote(s: DecisionStatus | null): { tone: 'ok' | 'warn'; text: string; install: boolean } | null {
  if (!s || s.provider !== 'local') return null
  if (s.reachable) return { tone: 'ok', text: 'The decision server answers.', install: false }
  const why = !s.installed
    ? 'The decision server is not installed.'
    : s.unitActive === false
      ? 'The decision server is installed but not running.'
      : 'The decision server is not installed or not running.'
  return { tone: 'warn', text: `${why} Until it answers, the extraction model makes these judgments, so memory keeps working. To install and start it:`, install: true }
}
