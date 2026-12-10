// @vitest-environment happy-dom
import { act } from 'react'
import { afterEach, describe, expect, test, vi } from 'vitest'
import { mount } from '../../../test/mount'
import { SlotDrawer } from '../SlotDrawer'
import { acceptanceLine, tuneBody, type TuneStored } from '../QuickTuning'
import { profileRows, slotRows } from '../rows'
import { profileFromTune, setFlag, stagedKeys } from '../tuneProfile'

const stored = (tune: Record<string, unknown> = {}): TuneStored => ({ tune, n_gpu_layers: -1, threads: 0 })
const base = profileRows([{ name: 'fast', ctx_size: 8192, flags: '-np 2 -b 512 -ctk q8_0 -ctv q8_0 -ngl 99', speculation: 'auto' }])[0]
const wire = (metrics: Record<string, unknown> = {}) => ({ name: 'agent', status: 'serving', model: 'qwen3', type: 'llm', group: 'chat', backend: 'vulkan', device: 'gpu-vulkan', provider: 'llama-server', profile: 'fast', mem_mb: 1024, metrics })

afterEach(() => {
  vi.unstubAllGlobals()
  document.body.innerHTML = ''
})

describe('save a slot as a profile', () => {
  test('lays the staged values over the base profile and keeps the rest', () => {
    const { profile, name } = profileFromTune(base, 'agent', { ctx_size: '16384', parallel: '4', kv_cache_type: 'f16', speculation: 'off' }, stored({ batch_size: 1024 }), ['fast'])
    expect(name).toBe('agent-fast')
    expect(profile.ctx).toBe(16384)
    expect(profile.parallel).toBe(4)
    expect(profile.typed.speculation).toBe('off')
    expect(profile.flags).toContain('-ngl 99')
    expect(profile.flags).toMatch(/-np 4/)
    expect(profile.flags).toMatch(/--batch-size 1024/)
    expect(profile.flags).not.toContain('-b 512')
    expect(profile.flags).toMatch(/--cache-type-k f16/)
    expect(profile.flags).toMatch(/--cache-type-v f16/)
    expect(profile.flags).not.toContain('q8_0')
  })

  test('picks a free name', () => {
    expect(profileFromTune(base, 'agent', { ctx_size: '1024' }, stored(), ['agent-fast']).name).toBe('agent-fast-2')
  })

  test('a cleared value is not carried over', () => {
    expect(stagedKeys({ ctx_size: '' }, stored({ ctx_size: 4096 }))).toEqual([])
    expect(setFlag('-np 2 --parallel=3 -ngl 9', ['-np', '--parallel'], '-np', '5')).toBe('-ngl 9 -np 5')
  })

  test('speculation travels in the slot config body', () => {
    expect(tuneBody({ speculation: 'ngram' })).toEqual({ tune: { speculation: 'ngram' } })
    expect(tuneBody({ speculation: '' })).toEqual({ tune: { speculation: null } })
  })
})

describe('slot drawer speculation', () => {
  const open = (row: ReturnType<typeof slotRows>[0], extra: Partial<Parameters<typeof SlotDrawer>[0]> = {}) => {
    vi.stubGlobal('fetch', vi.fn(async () => new Response(JSON.stringify({ tune: {} }), { status: 200, headers: { 'content-type': 'application/json' } })))
    return mount(<SlotDrawer row={row} profiles={base ? [base] : []} backends={[]} onClose={() => undefined} onAction={() => undefined} onChangeProfile={() => undefined} onApplyTune={async () => undefined} {...extra} />)
  }

  test('shows the live acceptance line from the slot status', async () => {
    const row = slotRows([wire({ spec: { live_acceptance: 0.534 } })])[0]
    const m = open(row)
    await act(async () => { await new Promise((r) => setTimeout(r, 20)) })
    expect(document.body.querySelector('[data-testid="spec-live"]')?.textContent).toBe('Drafting now: 53% of drafted tokens accepted over the last 30 s')
    m.unmount()
  })

  test('says so when the slot is not drafting', () => {
    expect(acceptanceLine(null)).toMatch(/not drafting/i)
    expect(acceptanceLine(undefined)).toBeNull()
  })

  test('offers Save as profile once an override is staged', async () => {
    const row = slotRows([wire()])[0]
    const saved: string[] = []
    const m = open(row, { onSaveAsProfile: (r) => saved.push(r.name) })
    await act(async () => { await new Promise((r) => setTimeout(r, 20)) })
    const find = () => [...document.body.querySelectorAll('button')].find((b) => b.textContent === 'Save as profile')
    expect(find()).toBeUndefined()
    const input = document.body.querySelector<HTMLInputElement>('input[aria-label="Context size"]')
    if (!input) throw new Error('no context field')
    await act(async () => {
      Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value')?.set?.call(input, '4096')
      input.dispatchEvent(new Event('input', { bubbles: true }))
    })
    await act(async () => { find()?.click() })
    expect(saved).toEqual(['agent'])
    m.unmount()
  })
})
