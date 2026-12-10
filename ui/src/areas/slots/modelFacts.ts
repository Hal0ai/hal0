// The model drawer's file facts: what the form holds, what a save sends, and how the
// capability overrides read. Ported from 1.9 (ui/src/dash/cap-overrides.ts, model-drawer.jsx
// modelBaseline / deriveModelChanges). A fact is about the file; tuning stays on the profile (ADR-0029).
// The route is PUT /api/models/{id} (src/hal0/api/routes/models.py:998): an absent key keeps the stored
// value, an explicit null clears it.
import { COPY } from './copy'
import type { ModelFacts } from './rows'

export type Tri = 'auto' | 'on' | 'off'
export type CapId = 'mtp' | 'jinja'

export interface FactsForm {
  provider: string
  chatTemplate: string
  mtp: Tri
  jinja: Tri
  mmproj: string
  draft: string
}

/** The runtime families the route accepts as an engine (src/hal0/model_meta/__init__.py:186). The page asks /api/meta/enums first. */
export const RUNTIME_FAMILIES = ['llama-server', 'flm', 'kokoro', 'qwen3tts', 'moonshine', 'comfyui', 'halogen']

const tri = (v: boolean | null): Tri => (v === true ? 'on' : v === false ? 'off' : 'auto')
const triBody = (v: Tri): boolean | null => (v === 'on' ? true : v === 'off' ? false : null)

export function formOf(f: ModelFacts | undefined): FactsForm {
  return {
    provider: f?.provider ?? '',
    chatTemplate: f?.chatTemplate ?? 'auto',
    mtp: tri(f?.mtp ?? null),
    jinja: tri(f?.jinja ?? null),
    mmproj: f?.mmproj ?? '',
    draft: f?.draft ?? '',
  }
}

/** Only the facts that changed are sent. Auto is null; an emptied path clears the fact. */
export function factsBody(base: FactsForm, form: FactsForm): Record<string, unknown> {
  const body: Record<string, unknown> = {}
  if (form.provider !== base.provider) body.provider = form.provider === '' ? null : form.provider
  if (form.chatTemplate !== base.chatTemplate) body.chat_template = form.chatTemplate === 'auto' ? null : form.chatTemplate
  if (form.mtp !== base.mtp) body.mtp = triBody(form.mtp)
  if (form.jinja !== base.jinja) body.jinja = triBody(form.jinja)
  if (form.mmproj.trim() !== base.mmproj.trim()) body.mmproj = form.mmproj.trim() === '' ? null : form.mmproj.trim()
  if (form.draft.trim() !== base.draft.trim()) body.draft = form.draft.trim() === '' ? null : form.draft.trim()
  return body
}

export const CAPS: CapId[] = ['mtp', 'jinja']

export const capLabel = (id: CapId): string => (id === 'mtp' ? COPY.label.capMtp : COPY.label.capJinja)

/** Auto is not shown: only a fact that was set by hand is listed, in the order CAPS has. */
export const overridden = (form: FactsForm): { id: CapId; value: boolean }[] =>
  CAPS.filter((id) => form[id] !== 'auto').map((id) => ({ id, value: form[id] === 'on' }))

export const remaining = (form: FactsForm): CapId[] => CAPS.filter((id) => form[id] === 'auto')

/** One line for an override chip. Forcing a fact on is the plain fact; off says what hal0 then does. */
export function overrideSummary(id: CapId, value: boolean): string {
  if (value) return COPY.tip.capOnNote.replace('{cap}', capLabel(id))
  return id === 'mtp' ? COPY.tip.capMtpOff : COPY.tip.capJinjaOff
}

export const capTip = (id: CapId): string => (id === 'mtp' ? COPY.tip.capMtpTip : COPY.tip.capJinjaTip)

export interface TemplateOption {
  id: string
  label: string
  broken: boolean
  error: string | null
}

/** The chat templates (src/hal0/api/routes/chat_templates.py `_entry`: id, label, valid, error). Auto comes first. */
export function templateOptions(raw: unknown): TemplateOption[] {
  const rows = Array.isArray(raw) ? raw : []
  const out: TemplateOption[] = [{ id: 'auto', label: COPY.label.templateAuto, broken: false, error: null }]
  for (const r of rows) {
    const o = (r && typeof r === 'object' ? r : {}) as Record<string, unknown>
    const id = typeof o.id === 'string' ? o.id : ''
    if (id === '' || id === 'auto') continue
    out.push({
      id,
      label: typeof o.label === 'string' && o.label !== '' ? o.label : id,
      broken: o.valid === false,
      error: typeof o.error === 'string' ? o.error : null,
    })
  }
  return out
}

/** A stored template the catalogue no longer lists still shows, so the select never lies about the value. */
export function withStored(options: TemplateOption[], stored: string): TemplateOption[] {
  return options.some((o) => o.id === stored) ? options : [...options, { id: stored, label: stored, broken: false, error: null }]
}

/** The engines the select offers: the page's list, with the stored one kept even when the list lacks it. */
export function engineIds(families: unknown, stored: string): string[] {
  const list = Array.isArray(families) ? families.filter((f): f is string => typeof f === 'string') : []
  const ids = list.length > 0 ? list : RUNTIME_FAMILIES
  return stored !== '' && !ids.includes(stored) ? [...ids, stored] : ids
}

const BLURB: Record<string, string> = {
  'llama-server': 'engineLlama',
  flm: 'engineFlm',
  kokoro: 'engineKokoro',
  qwen3tts: 'engineQwenTts',
  moonshine: 'engineMoonshine',
  comfyui: 'engineComfy',
  halogen: 'engineHalogen',
}

export const engineBlurb = (id: string): string => COPY.tip[BLURB[id] ?? ''] ?? ''

/** The lane id as a person reads it: gpu-rocm is GPU · ROCm. */
export function laneLabel(lane: string): string {
  const [kind, via] = lane.split('-')
  const head = kind.toUpperCase()
  const tail = via === 'rocm' ? 'ROCm' : via === 'vulkan' ? 'Vulkan' : via ? via.toUpperCase() : ''
  return tail ? `${head} · ${tail}` : head
}

/** What a refused save says: the drafter's own first reason, else the route's message. */
export function saveError(e: unknown, fallback: string): { field: 'draft' | 'projector' | null; text: string } {
  const err = e as { code?: string; message?: string; details?: Record<string, unknown> } | null
  const code = err?.code ?? ''
  const message = typeof err?.message === 'string' && err.message !== '' ? err.message : fallback
  if (code === 'model.draft_mismatch') {
    const reasons = err?.details?.reasons
    const first = Array.isArray(reasons) && typeof reasons[0] === 'string' ? reasons[0] : COPY.text.draftNoReason
    return { field: 'draft', text: String(first) }
  }
  if (code.startsWith('model.draft_')) return { field: 'draft', text: message }
  if (code.startsWith('model.mmproj_') || code === 'model.vision_requires_mmproj') return { field: 'projector', text: message }
  return { field: null, text: message }
}
