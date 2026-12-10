// "Save as profile" on a slot: the profile its staged overrides would make (ported from the
// 1.9 slot drawer, slot-modals.jsx onTuneSaveAsProfile). The profile owns tuning, so a new
// profile is the slot's base profile with every staged value laid on top.
import { shownText, type TuneDraft, type TuneKey, type TuneStored } from './QuickTuning'
import { isValidProfileName, type ProfileRow } from './rows'
import type { Speculation } from './profileTyped'

/** The flag spellings a quick value is written with: the short one first, then the long ones. */
const FLAGS: Partial<Record<TuneKey, { canon: string; names: string[]; also?: string[] }>> = {
  parallel: { canon: '-np', names: ['-np', '--parallel'] },
  batch_size: { canon: '--batch-size', names: ['-b', '--batch-size'] },
  ubatch_size: { canon: '--ubatch-size', names: ['-ub', '--ubatch-size'] },
  flash_attn: { canon: '--flash-attn', names: ['-fa', '--flash-attn'] },
  kv_cache_type: { canon: '--cache-type-k', names: ['-ctk', '--cache-type-k'], also: ['--cache-type-v', '-ctv'] },
}

/** Flags text with one flag set to a value, replacing every spelling it already has. */
export function setFlag(flags: string, names: string[], canon: string, value: string): string {
  const esc = (n: string) => n.replace(/[.*+?^${}()|[\]\\]/g, '\\$&')
  const re = new RegExp(`(^|\\s)(?:${names.map(esc).join('|')})(?:\\s+|=)\\S+`, 'g')
  const kept = flags.replace(re, '$1').replace(/\s{2,}/g, ' ').trim()
  return `${kept} ${canon} ${value}`.trim()
}

/** The keys the staged state sets on the slot, not the profile. Empty text means the profile's. */
export function stagedKeys(draft: TuneDraft, stored: TuneStored): TuneKey[] {
  const keys: TuneKey[] = ['ctx_size', 'parallel', 'batch_size', 'ubatch_size', 'kv_cache_type', 'flash_attn', 'speculation']
  return keys.filter((k) => shownText(k, draft, stored) !== '')
}

/** The profile a slot's staged overrides make: the base with each value laid on top. */
export function profileFromTune(base: ProfileRow, slot: string, draft: TuneDraft, stored: TuneStored, taken: string[]): { profile: ProfileRow; name: string } {
  let { ctx, flags, parallel } = { ctx: base.ctx, flags: base.flags, parallel: base.parallel }
  const typed = { ...base.typed }
  for (const key of stagedKeys(draft, stored)) {
    const text = shownText(key, draft, stored)
    if (key === 'ctx_size') ctx = Number(text)
    else if (key === 'speculation') typed.speculation = text as Speculation
    else {
      const spec = FLAGS[key]
      if (!spec) continue
      flags = setFlag(flags, [...spec.names, ...(spec.also ?? [])], spec.canon, text)
      if (key === 'kv_cache_type') flags = setFlag(flags, ['-ctv', '--cache-type-v'], '--cache-type-v', text)
      if (key === 'parallel') parallel = Number(text)
    }
  }
  // A name the profile list takes: slot name plus base name, trimmed to the 32 the server allows.
  const stem = `${slot}-${base.name}`.toLowerCase().slice(0, 28)
  let name = stem
  for (let n = 2; taken.includes(name) || !isValidProfileName(name); n++) {
    name = `${stem}-${n}`
    if (n > 50) break
  }
  // The profile keeps the base's name: the form treats a new name as a copy of it.
  return { name, profile: { ...base, ctx, flags, parallel, typed } }
}
