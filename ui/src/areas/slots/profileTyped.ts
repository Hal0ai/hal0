// The typed profile fields (#4629): what the profile form shows beyond context, parallel and flags,
// and how they travel to the profile routes. Wording ported from the 1.9 profile form.
// Profile owns tuning (ADR-0031): every field here is the profile's, not the model's.

export type Thinking = 'auto' | 'on' | 'off'
export type Vision = 'auto' | 'off'
export type Speculation = 'auto' | 'off' | 'ngram'

export const REASONING_EFFORTS = ['default', 'minimal', 'low', 'medium', 'high', 'xhigh', 'max'] as const

/** What a stored profile holds in the fields the form shows as typed rows. */
export interface ProfileTyped {
  intent: string
  /** The runtime key the profile pins ('' = Auto). */
  runner: string
  thinking: Thinking
  effort: string
  /** The thinking-token cap as typed: '' = unlimited, '0' = end thinking at once. */
  budget: string
  vision: Vision
  speculation: Speculation
}

export const DEFAULT_TYPED: ProfileTyped = { intent: '', runner: '', thinking: 'auto', effort: 'default', budget: '', vision: 'auto', speculation: 'auto' }

type Obj = Record<string, unknown>
const obj = (v: unknown): Obj => (v && typeof v === 'object' ? (v as Obj) : {})

/** Read the typed fields off a stored profile, so a save sends back what was stored. */
export function typedFromProfile(raw: unknown): ProfileTyped {
  const o = obj(raw)
  const effort = typeof o.reasoning_effort === 'string' && (REASONING_EFFORTS as readonly string[]).includes(o.reasoning_effort) ? o.reasoning_effort : 'default'
  const budget = typeof o.reasoning_budget === 'number' && o.reasoning_budget >= 0 ? String(o.reasoning_budget) : ''
  const speculation = o.speculation === 'off' || o.speculation === 'ngram' ? o.speculation : 'auto'
  return {
    intent: typeof o.intent === 'string' ? o.intent : '',
    runner: typeof o.runner === 'string' ? o.runner : '',
    thinking: o.enable_thinking === true ? 'on' : o.enable_thinking === false ? 'off' : 'auto',
    effort,
    budget,
    vision: o.vision === 'off' ? 'off' : 'auto',
    speculation,
  }
}

/** The problem with the budget text, or null. Blank is unlimited. */
export function budgetError(text: string): string | null {
  const t = text.trim()
  if (t === '') return null
  return /^\d+$/.test(t) ? null : 'Must be a whole number of tokens'
}

/** The API fields for the typed rows. Every one is sent, so a copy keeps what its source held. */
export function typedBody(t: ProfileTyped): Record<string, unknown> {
  const budget = t.budget.trim()
  return {
    intent: t.intent,
    // '' unpins the runtime on update (#2186); on create it is the same as none.
    runner: t.runner,
    enable_thinking: t.thinking === 'on' ? true : t.thinking === 'off' ? false : null,
    reasoning_effort: t.effort,
    reasoning_budget: budget === '' ? -1 : Number(budget),
    vision: t.vision,
    speculation: t.speculation,
  }
}

// ── Runtime options and engine knobs, from /api/system-info ──────────────────────────────

export interface Knob {
  env: string
  label: string
  kind: 'number' | 'enum' | 'bool'
  default?: string | null
  choices?: string[]
  minimum?: number | null
  maximum?: number | null
  memory?: boolean
  help?: string
}

export interface RuntimeOption {
  key: string
  title: string
  family: string
  state: string
  blurb: string
  knobs: Knob[]
  /** Names a profile may not set on this runtime (the server's knob_denied). */
  denied: string[]
}

export function runtimeOptions(systemInfo: unknown): RuntimeOption[] {
  const backends = obj(obj(systemInfo).backends)
  const tier = (b: Obj) => (b.tier === 'default' ? 0 : 1)
  return Object.entries(backends)
    .map(([key, v]) => {
      const b = obj(v)
      return { key, b, option: {
        key,
        title: typeof b.title === 'string' && b.title ? b.title : key,
        family: typeof b.runtime_family === 'string' ? b.runtime_family : '',
        state: typeof b.state === 'string' ? b.state : '',
        blurb: typeof b.blurb === 'string' ? b.blurb : '',
        knobs: Array.isArray(b.knobs) ? (b.knobs as Knob[]) : [],
        denied: Array.isArray(b.knob_denied) ? (b.knob_denied as string[]) : [],
      } }
    })
    .sort((a, z) => tier(a.b) - tier(z.b) || a.option.title.localeCompare(z.option.title))
    .map((x) => x.option)
}

/** The halogen engine has no n-gram drafter; the server refuses the value there. */
export const isHalogen = (o: RuntimeOption | undefined): boolean => o?.family === 'halogen'

/** The value `flags` sets for `env`, or null; the last token wins, as on the server. */
export function envValue(flags: string, env: string): string | null {
  let v: string | null = null
  for (const tok of flags.split(/\s+/)) {
    const eq = tok.indexOf('=')
    if (eq > 0 && tok.slice(0, eq) === env) v = tok.slice(eq + 1).replace(/^'(.*)'$/, '$1')
  }
  return v
}

/** Set or clear one HALOGEN_NAME=value token in the flags text. Other text is left as it was. */
export function setEnv(flags: string, env: string, value: string | null): string {
  const kept = flags.split(/\s+/).filter((tok) => tok !== '' && !(tok.indexOf('=') > 0 && tok.slice(0, tok.indexOf('=')) === env))
  if (value !== null && value !== '') kept.push(`${env}=${/^[A-Za-z0-9_@%+=:,./-]+$/.test(value) ? value : `'${value.replace(/'/g, `'"'"'`)}'`}`)
  return kept.join(' ')
}
