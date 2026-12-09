import { describe, expect, it } from 'vitest'
import { budgetError, envValue, runtimeOptions, setEnv, typedBody, typedFromProfile } from '../profileTyped'
import { profileRows } from '../rows'

const stored = { name: 'p', intent: 'MoE agents', runner: 'llamacpp-rocm', enable_thinking: false, reasoning_effort: 'high', reasoning_budget: 512, vision: 'off', speculation: 'ngram', flags: '-fa on' }

describe('typed profile fields', () => {
  it('reads every typed field off the stored profile', () => {
    expect(typedFromProfile(stored)).toEqual({ intent: 'MoE agents', runner: 'llamacpp-rocm', thinking: 'off', effort: 'high', budget: '512', vision: 'off', speculation: 'ngram' })
  })
  it('sends back exactly what was stored, so a save never overwrites a value the form did not change', () => {
    expect(typedBody(typedFromProfile(stored))).toEqual({ intent: 'MoE agents', runner: 'llamacpp-rocm', enable_thinking: false, reasoning_effort: 'high', reasoning_budget: 512, vision: 'off', speculation: 'ngram' })
    const [row] = profileRows([stored])
    expect(typedBody(row.typed).reasoning_budget).toBe(512)
  })
  it('maps the unset values to the API defaults', () => {
    expect(typedBody(typedFromProfile({ name: 'q' }))).toEqual({ intent: '', runner: '', enable_thinking: null, reasoning_effort: 'default', reasoning_budget: -1, vision: 'auto', speculation: 'auto' })
  })
  it('keeps 0 as "end thinking at once", distinct from blank', () => {
    expect(typedFromProfile({ reasoning_budget: 0 }).budget).toBe('0')
    expect(typedBody({ ...typedFromProfile({}), budget: '0' }).reasoning_budget).toBe(0)
    expect(budgetError('12x')).not.toBeNull()
    expect(budgetError('')).toBeNull()
  })
  it('edits halogen env tokens and leaves other text alone', () => {
    expect(setEnv('HALOGEN_KV_SLOTS=4 HALOGEN_X=1', 'HALOGEN_KV_SLOTS', '8')).toBe('HALOGEN_X=1 HALOGEN_KV_SLOTS=8')
    expect(setEnv('HALOGEN_X=1', 'HALOGEN_X', null)).toBe('')
    expect(envValue('HALOGEN_A=1 HALOGEN_A=2', 'HALOGEN_A')).toBe('2')
  })
  it('lists runtimes from the system-info shape with their knobs', () => {
    const opts = runtimeOptions({ backends: { halogen: { title: 'Halogen', runtime_family: 'halogen', tier: 'optional', state: 'installed', knobs: [{ env: 'HALOGEN_X', label: 'X', kind: 'number' }] }, llamacpp: { title: 'llama.cpp', runtime_family: 'llama-server', tier: 'default' } } })
    expect(opts.map((o) => o.key)).toEqual(['llamacpp', 'halogen'])
    expect(opts[1].knobs).toHaveLength(1)
  })
})
