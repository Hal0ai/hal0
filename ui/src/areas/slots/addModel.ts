// The Add a model dialog's logic: what each route sends and returns, the id a model
// gets, and how a scan, a commit and a pull read as plain facts. No React in here.

/** POST /api/models/inspect → variants (src/hal0/upstreams/huggingface.py group_quant_variants). */
export interface RepoVariant {
  id: string
  quant: string
  bytes: number
  complete: boolean
  parts: number
}
export interface RepoProjector {
  id: string
  quant: string
  bytes: number
}
export interface RepoDraft {
  id: string
  repo: string
  kind: string | null
  bytes: number
}
export interface RepoInfo {
  variants: RepoVariant[]
  projectors: RepoProjector[]
  drafts: RepoDraft[]
}

/** POST /api/models/suggest-quant (src/hal0/slots/capacity.py suggest_quantisation). */
export interface Suggestion {
  quant: string | null
  fitsNow: boolean | null
  reason: string
}

/** POST /api/models/scan/preview rows (src/hal0/services/models_service.py preview_scan_rows). */
export interface ScanRow {
  path: string
  name: string
  kind: string
  quant: string | null
  bytes: number
  ctx: number | null
  vision: boolean
  /** Whether the file is a model at all; a row that is not is listed as unidentified. */
  identified: boolean
  /** The id the model gets: the file name as a slug, the rule the scan route uses. */
  id: string
  /** The name the list shows: the file stem, or the id when the stem is only a hash. */
  label: string
  /** The name the box detected, shown in the tooltip when it differs from the label. */
  rawName: string
}

/** A name that is only a hex digest (a Hugging Face blob), which says nothing to a person. */
export const isHashName = (name: string) => /^[0-9a-f]{12,}$/i.test(name.replace(/\.[^.]+$/, ''))
export interface ScanSkip {
  path: string
  reason: string
}
export interface ScanResult {
  rows: ScanRow[]
  skipped: ScanSkip[]
}

/** POST /api/models/scan with rows → `added` ids and `skipped` paths with a reason. */
export interface CommitResult {
  added: string[]
  skipped: ScanSkip[]
}

const obj = (v: unknown): Record<string, unknown> => (v && typeof v === 'object' && !Array.isArray(v) ? (v as Record<string, unknown>) : {})
const list = (v: unknown): unknown[] => (Array.isArray(v) ? v : [])
const str = (v: unknown): string | null => (typeof v === 'string' && v.trim() !== '' ? v : null)
const num = (v: unknown): number | null => (typeof v === 'number' && Number.isFinite(v) ? v : null)

const QUANT = /(?:^|[^A-Za-z0-9])((?:IQ|Q)\d(?:_[A-Z0-9]+)*|BF16|F16|F32|MXFP4|NVFP4)(?![A-Za-z0-9])/i

/** The quantisation token of a file name, upper case, or null. Mirrors src/hal0/registry/detect.py quant_from_filename. */
export function quantOf(name: string): string | null {
  const m = QUANT.exec(name.split('/').pop() ?? name)
  return m ? m[1].toUpperCase() : null
}

/**
 * The id a model gets. The scan route slugs the file stem (src/hal0/registry/discover.py
 * _normalise_id: lower case, runs of other characters become one dash); a pull names its
 * own id, so a Hugging Face pull uses the same slug of the chosen file.
 */
export function modelIdOf(fileName: string): string {
  const stem = (fileName.split('/').pop() ?? fileName).replace(/\.[^.]+$/, '')
  const slug = stem.toLowerCase().replace(/[^a-z0-9]+/g, '-').replace(/^-+|-+$/g, '')
  return slug === '' ? 'model' : slug
}

export function repoOk(value: string): boolean {
  return /^[^/\s]+\/[^/\s]+$/.test(value.trim())
}

/** A pasted Hugging Face address reads as the owner/name it points at. */
export function repoFrom(value: string): string {
  const v = value.trim()
  const m = /^https?:\/\/huggingface\.co\/([^/\s]+\/[^/\s?#]+)/i.exec(v)
  return m ? m[1] : v
}

export function readRepo(payload: unknown): RepoInfo {
  const o = obj(payload)
  return {
    variants: list(o.variants).map((v) => {
      const r = obj(v)
      const id = str(r.id) ?? ''
      return { id, quant: str(r.quant) ?? quantOf(id) ?? '', bytes: num(r.size_bytes) ?? 0, complete: r.complete !== false, parts: num(r.parts) ?? 1 }
    }).filter((v) => v.id !== ''),
    projectors: list(o.mmproj).map((v) => {
      const r = obj(v)
      return { id: str(r.id) ?? '', quant: str(r.quant) ?? '', bytes: num(r.size_bytes) ?? 0 }
    }).filter((v) => v.id !== ''),
    drafts: list(o.drafts).map((v) => {
      const r = obj(v)
      return { id: str(r.id) ?? '', repo: str(r.repo) ?? '', kind: str(r.kind_hint), bytes: num(r.size_bytes) ?? 0 }
    }).filter((v) => v.id !== ''),
  }
}

export function readSuggestion(payload: unknown): Suggestion {
  const o = obj(payload)
  return { quant: str(o.quant), fitsNow: typeof o.fits_now === 'boolean' ? o.fits_now : null, reason: str(o.reason) ?? '' }
}

/** The projector a pull takes unless the person picks: F16, BF16, the model's own quantisation, the smallest. */
export function defaultProjector(projectors: RepoProjector[], quant: string): RepoProjector | null {
  if (projectors.length === 0) return null
  const by = (q: string) => projectors.filter((p) => p.quant.toUpperCase() === q).sort((a, b) => a.id.localeCompare(b.id))[0]
  return by('F16') ?? by('BF16') ?? (quant ? by(quant.toUpperCase()) : undefined) ?? [...projectors].sort((a, b) => a.bytes - b.bytes || a.id.localeCompare(b.id))[0]
}

export type Fit = 'fits' | 'tight' | 'no' | 'unknown'

/** One quantisation against the free memory: fits, within 10% of it, or too big. Same cut as the feasibility route. */
export function fitOf(bytes: number, freeBytes: number): Fit {
  if (freeBytes <= 0 || bytes <= 0) return 'unknown'
  if (bytes > freeBytes) return 'no'
  return bytes > freeBytes * 0.9 ? 'tight' : 'fits'
}

/** The file stem when it reads as a name; else the detected name; else the id the file gets. */
function readableName(path: string, detected: string | null): string {
  const file = path.split('/').pop() ?? path
  const stem = file.replace(/\.[^.]+$/, '')
  if (stem !== '' && !isHashName(stem)) return stem
  if (detected && !isHashName(detected)) return detected
  return stem !== '' && !isHashName(stem) ? stem : modelIdOf(path)
}

/** What a scan preview adds up to. */
export function readScan(payload: unknown): ScanResult {
  const o = obj(payload)
  const rows: ScanRow[] = list(o.preview).map((v) => {
    const r = obj(v)
    const path = str(r.path) ?? ''
    const kind = str(r.kind) ?? 'unknown'
    const hints = obj(r.raw_hints)
    return {
      path,
      name: str(r.suggested_name) ?? path.split('/').pop() ?? path,
      kind,
      quant: str(hints.quant) ?? quantOf(path),
      bytes: num(r.size_bytes) ?? 0,
      ctx: num(r.context_length),
      vision: list(r.suggested_capabilities).includes('vision'),
      identified: kind !== 'unknown',
      id: modelIdOf(path),
      label: readableName(path, str(r.suggested_name)),
      rawName: str(r.suggested_name) ?? '',
    }
  })
  const skipped = list(o.skipped).map((v) => {
    const r = obj(v)
    return { path: str(r.path) ?? '', reason: str(r.reason) ?? '' }
  })
  return { rows, skipped }
}

export function readCommit(payload: unknown): CommitResult {
  const o = obj(payload)
  return {
    added: list(o.added).map((a) => (typeof a === 'string' ? a : (str(obj(a).id) ?? ''))).filter((a) => a !== ''),
    skipped: list(o.skipped).map((v) => {
      const r = obj(v)
      return { path: str(r.path) ?? '', reason: str(r.reason) ?? '' }
    }),
  }
}

/** A commit that registered some rows and refused others is a partial failure; the refused ones stay selected for another try. */
export function commitOutcome(selected: number, result: CommitResult): 'all' | 'partial' | 'none' {
  if (result.skipped.length === 0 && result.added.length > 0) return 'all'
  return result.added.length === 0 || selected === 0 ? 'none' : 'partial'
}

/** One pull as the dialog shows it (a row of GET /api/models/pulls). */
export interface PullView {
  state: 'queued' | 'running' | 'completed' | 'failed' | 'cancelled'
  percent: number
  doneBytes: number
  totalBytes: number
  error: string | null
  files: { name: string; kind: string; percent: number }[]
}

export function readPull(payload: unknown): PullView | null {
  const o = obj(payload)
  if (Object.keys(o).length === 0) return null
  const raw = (str(o.state) ?? 'queued').toLowerCase()
  const state: PullView['state'] = raw === 'running' || raw === 'completed' || raw === 'failed' || raw === 'cancelled' || raw === 'queued' ? raw : raw === 'done' ? 'completed' : raw === 'canceled' ? 'cancelled' : 'running'
  const total = num(o.bytes_total) ?? 0
  const done = num(o.bytes_downloaded) ?? 0
  return {
    state,
    percent: total > 0 ? Math.min(100, Math.round((done / total) * 100)) : 0,
    doneBytes: done,
    totalBytes: total,
    error: str(o.error),
    files: list(o.files).map((f) => {
      const r = obj(f)
      const t = num(r.bytes_total) ?? 0
      return { name: str(r.hf_filename) ?? '', kind: str(r.kind) ?? 'model', percent: t > 0 ? Math.min(100, Math.round(((num(r.bytes_done) ?? 0) / t) * 100)) : 0 }
    }),
  }
}

/** The disk a pull needs against what the model store has free; null when the free space is unknown. */
export function diskShort(needBytes: number, freeDiskBytes: number | null): boolean {
  return freeDiskBytes !== null && needBytes > freeDiskBytes
}

/** The drafter's own first reason for a mismatch (POST /api/models/inspect-draft fit.reasons), else the fallback sentence. */
export function draftVerdict(reasons: unknown, fallback: string): string {
  const first = Array.isArray(reasons) ? reasons.find((r): r is string => typeof r === 'string' && r !== '') : undefined
  return first ?? fallback
}
