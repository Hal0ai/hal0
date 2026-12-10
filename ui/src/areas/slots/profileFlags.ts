// What the profile form says when the Flags text holds something the server refuses (#4629).
// Wording and order ported from the 1.9 profile drawer, which mirrored the server's 400s so a
// save never meets them: hardware, hal0-managed, model-fact, host-owned flags and bare values.
import {
  echo,
  findHalogenDenied,
  findHalogenMalformed,
  findHalogenOutOfRange,
  findHostOwnedFlags,
  findManagedFlags,
  findModelFactFlags,
  findPositionalArgs,
  findSlotHardwareFlags,
  halogenValueProblem,
  HALOGEN_MAX_VALUE_BYTES,
  MANAGED_FLAG_SOURCE,
  MODEL_FACT_FLAG_SOURCE,
  screenCanon,
  SPEC_TYPE_REFUSAL,
  tokenizeFlags,
} from './flagsTune.js'
import type { Knob } from './profileTyped'

const also = (rest: string[]) => (rest.length > 0 ? ` (also: ${rest.join(', ')})` : '')

function managed(offenders: string[]): string {
  const first = offenders[0]
  const src = MANAGED_FLAG_SOURCE as Record<string, string>
  const where = src[first] || src[screenCanon(first)] || 'the slot/model configuration'
  const rest = offenders.length > 1 ? ` (also managed: ${offenders.slice(1).join(', ')})` : ''
  return `${first} is computed by hal0 and can't be set here — it comes from ${where}. Remove it.${rest}`
}

function hardware(offenders: string[]): string {
  return `${offenders[0]} is hardware — it belongs on the slot (device · NGL · THREADS grid), not the profile. Remove it.${also(offenders.slice(1))}`
}

function modelFact(offenders: string[]): string {
  const first = offenders[0]
  const name = screenCanon(first.split(/[ =]/)[0]) as string
  const where = (MODEL_FACT_FLAG_SOURCE as Record<string, string>)[name]
  const why = name === '--spec-type'
    ? SPEC_TYPE_REFUSAL
    : where
      ? `it is a fact about the model file, set on ${where}, not on the profile`
      : name === '--spec-draft-device' || name === '--mmproj-device'
        ? "hal0 derives it from the slot's device"
        : 'it breaks the reasoning split hal0 depends on'
  return `${first} can't be set on a profile — ${why}. Remove it.${also(offenders.slice(1))}`
}

function hostOwned(offenders: string[]): string {
  return `${offenders[0]} can't be set on a profile — it fetches a model, reads or writes a host file, opens or shapes a listener, or sets auth/TLS, and hal0 manages all of that for the slot. Remove it.${also(offenders.slice(1))}`
}

function positional(args: string[]): string {
  return `“${args[0]}” has no flag in front of it — every value must follow its flag. Remove it or add the flag.${also(args.slice(1))}`
}

/** The refusal for a halogen runtime's flags, which are HALOGEN_NAME=value tokens. */
function halogen(text: string, knobs: Knob[], denied: string[]): string | null {
  const quote = tokenizeFlags(text).error as string | undefined
  if (quote) return quote
  const bad = findHalogenMalformed(text) as string[]
  if (bad.length) {
    const first = bad[0]
    const rest = bad.length > 1 ? ` (also: ${bad.slice(1).map(echo).join(', ')})` : ''
    if (/^HALOGEN_[A-Z0-9_]+=$/.test(first)) return `${first} needs a value — remove the token to leave it at the engine default.${rest}`
    const held = /^(HALOGEN_[A-Z0-9_]+)=([\s\S]+)$/.exec(first)
    const problem = held ? halogenValueProblem(held[2]) : null
    if (held && problem === 'control') return `${held[1]} holds a control character (a tab or a line break, say), which the slot's unit file cannot carry. Rewrite the value without it.${rest}`
    if (held && problem === 'long') return `${held[1]} is longer than ${HALOGEN_MAX_VALUE_BYTES} bytes, which is all the slot's unit file can carry. Shorten the value.${rest}`
    return `“${first}” is not a HALOGEN_NAME=value setting — this runtime reads its tuning from HALOGEN_* variables, one NAME=value per token (quote a value that has spaces). Remove it or rewrite it.${rest}`
  }
  const gone = findHalogenDenied(text, knobs, denied) as string[]
  if (gone.length) return `${gone[0]} can't be set on a profile — hal0 sets it from the slot, the model, or this profile's own context, thinking, vision and speculation fields. Remove it.${also(gone.slice(1))}`
  const range = findHalogenOutOfRange(text, knobs) as { name: string; message: string }[]
  if (range.length) return `${range[0].message}.${range.length > 1 ? ` (also: ${range.slice(1).map((r) => r.name).join(', ')})` : ''}`
  return null
}

/**
 * The message for the first thing wrong in the Flags text, or null. The server screens the whole
 * text on every save with no grandfathering, so this does too. Hardware comes first so -ngl, which
 * is in both sets, says it belongs on the slot.
 */
export function flagsError(text: string, engine: { knobs: Knob[]; denied: string[] } | null): string | null {
  if (engine) return halogen(text, engine.knobs, engine.denied)
  const quote = tokenizeFlags(text).error as string | undefined
  if (quote) return quote
  const hw = findSlotHardwareFlags(text) as string[]
  if (hw.length) return hardware(hw)
  const mg = findManagedFlags(text) as string[]
  if (mg.length) return managed(mg)
  const facts = findModelFactFlags(text) as string[]
  if (facts.length) return modelFact(facts)
  const host = findHostOwnedFlags(text) as string[]
  if (host.length) return hostOwned(host)
  const pos = findPositionalArgs(text) as string[]
  if (pos.length) return positional(pos)
  return null
}
