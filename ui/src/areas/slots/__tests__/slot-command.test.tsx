// @vitest-environment happy-dom
import { act } from 'react'
import { afterEach, describe, expect, test, vi } from 'vitest'
import { mount } from '../../../test/mount'
import { SlotDrawer } from '../SlotDrawer'
import { slotRows } from '../rows'

const row = slotRows([
  { name: 'agent', status: 'serving', model: 'qwen3-8b-q4', type: 'llm', group: 'chat', backend: 'vulkan', device: 'gpu-vulkan', provider: 'llama-server', profile: 'agent', mem_mb: 1024, metrics: {} },
])[0]

function drawer() {
  return mount(<SlotDrawer row={row} profiles={[]} backends={[]} onClose={() => undefined} onAction={() => undefined} onChangeProfile={() => undefined} onApplyTune={async () => undefined} />)
}
async function settle() {
  await act(async () => {
    await new Promise((r) => setTimeout(r, 20))
  })
}
const reply = (status: number, body: unknown) => vi.stubGlobal('fetch', vi.fn(async () => new Response(JSON.stringify(body), { status, headers: { 'content-type': 'application/json' } })))

afterEach(() => {
  vi.unstubAllGlobals()
  document.body.innerHTML = ''
})

describe('slot drawer launch command', () => {
  test('shows the resolved command', async () => {
    reply(200, { name: 'agent', argv: ['llama-server', '-m', 'qwen3', '--port', '8101'], provenance: [], removed: 0, footprint: null })
    drawer()
    await settle()
    expect(document.body.querySelector('.slots-command')?.textContent).toBe('llama-server -m qwen3 --port 8101')
  })

  test('says so when the slot has no command', async () => {
    reply(200, { name: 'agent', argv: null, provenance: [], removed: 0, footprint: null })
    drawer()
    await settle()
    expect(document.body.querySelector('.slots-command')).toBeNull()
    expect(document.body.textContent).toContain('no command to show')
  })

  test('shows an error when the route fails', async () => {
    reply(500, { error: { code: 'slots.resolve_failed', message: 'boom' } })
    drawer()
    await settle()
    expect(document.body.textContent).toContain('could not be read')
  })

  test('keeps the label, the command and the copy button in separate elements', async () => {
    const long = 'ghcr.io/example/runner@sha256:' + 'a'.repeat(64)
    reply(200, { name: 'agent', argv: [long, '-m', 'qwen3'], provenance: [], removed: 0, footprint: null })
    drawer()
    await settle()
    const cmd = document.body.querySelector('.slots-command') as HTMLElement
    const head = [...document.body.querySelectorAll('h3.slots-drawer-head')].find((h) => h.textContent === 'Launch command') as HTMLElement
    expect(head).toBeTruthy()
    expect(head.contains(cmd) || cmd.contains(head)).toBe(false)
    expect(cmd.textContent).toBe(`${long} -m qwen3`)
    expect(cmd.textContent).not.toContain('Launch command')
    const copy = [...document.body.querySelectorAll('button')].find((b) => b.getAttribute('aria-label') === 'Copy command') as HTMLElement
    expect(copy).toBeTruthy()
    expect(cmd.contains(copy)).toBe(false)
  })
})
