// @vitest-environment happy-dom
import { act } from 'react'
import { afterEach, describe, expect, test, vi } from 'vitest'
import { mount } from '../../../test/mount'
import { SlotModals } from '../SlotModals'
import { profileRows, slotRows } from '../rows'

const wire = { name: 'agent', status: 'serving', model: 'qwen3-8b-q4', type: 'llm', group: 'chat', backend: 'vulkan', device: 'gpu-vulkan', provider: 'llama-server', profile: 'fast', mem_mb: 1024, metrics: {} }

const profiles = profileRows([
  { name: 'fast', ctx_size: 8192, flags: '-np 2 -ngl 99', runner: 'llama-vulkan', enable_thinking: true, reasoning_effort: 'low', reasoning_budget: 512, vision: 'auto', speculation: 'auto' },
  { name: 'deep', ctx_size: 32768, flags: '-np 1 -ngl 99 --no-mmap', runner: 'llama-rocm', enable_thinking: false, reasoning_effort: 'high', reasoning_budget: 0, vision: 'off', speculation: 'ngram' },
])

afterEach(() => {
  vi.unstubAllGlobals()
  document.body.innerHTML = ''
})

/** The two resolved reads the preview waits on: the current profile and the picked one. */
function stubResolved(now: Record<string, unknown>, next: Record<string, unknown>) {
  vi.stubGlobal('fetch', vi.fn(async (url: string) => {
    const pick = String(url).includes('profile=deep') ? next : now
    return new Response(JSON.stringify({ tune_effective: pick }), { status: 200, headers: { 'content-type': 'application/json' } })
  }))
}

async function pick(value: string) {
  const select = document.body.querySelector<HTMLSelectElement>('select')
  if (!select) throw new Error('no profile select')
  await act(async () => {
    Object.getOwnPropertyDescriptor(HTMLSelectElement.prototype, 'value')?.set?.call(select, value)
    select.dispatchEvent(new Event('change', { bubbles: true }))
  })
  await act(async () => {
    await new Promise((r) => setTimeout(r, 30))
  })
}

const changes = (): string[] => [...document.body.querySelectorAll('.slots-changes-row:not(.slots-changes-head)')].map((r) => [...r.children].map((c) => c.textContent).join('|'))

describe('profile change preview', () => {
  test('lists the typed profile fields and the flags that differ', async () => {
    stubResolved({ ctx_size: 8192 }, { ctx_size: 32768 })
    const row = slotRows([wire])[0]
    mount(<SlotModals modal={{ kind: 'profile', row }} models={[]} profiles={profiles} slots={[row]} freeBytes={0} onClose={() => undefined} onConfirm={async () => undefined} />)
    await pick('deep')
    const rows = changes()
    const has = (label: string, a: string, b: string) => expect(rows).toContain(`${label}|${a}|${b}`)
    expect(rows.some((r) => r.startsWith('Runtime|'))).toBe(true)
    has('Thinking', 'on', 'off')
    has('Effort', 'low', 'high')
    has('Budget', '512', '0')
    has('Vision', 'auto', 'off')
    has('Speculation', 'auto', 'ngram')
    expect(rows.some((r) => r.startsWith('Flags|') && r.includes('--no-mmap'))).toBe(true)
    has('Context size', '8192', '32768')
  })

  test('says nothing changes when two profiles are the same', async () => {
    stubResolved({ ctx_size: 8192 }, { ctx_size: 8192 })
    const same = [profiles[0], { ...profiles[0], name: 'twin' }]
    const row = slotRows([{ ...wire, profile: 'fast' }])[0]
    mount(<SlotModals modal={{ kind: 'profile', row }} models={[]} profiles={same} slots={[row]} freeBytes={0} onClose={() => undefined} onConfirm={async () => undefined} />)
    await pick('twin')
    expect(changes()).toEqual([])
    expect(document.body.textContent).toMatch(/nothing/i)
  })
})
