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
  return mount(<SlotDrawer row={row} profiles={[]} backends={[]} onClose={() => undefined} onAction={() => undefined} onChangeProfile={() => undefined} />)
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
})
