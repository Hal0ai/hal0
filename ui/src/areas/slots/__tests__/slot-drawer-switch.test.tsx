// @vitest-environment happy-dom
// Edits staged on one slot must never show on, or be saved to, another slot.
import { act, useState } from 'react'
import { afterEach, expect, test, vi } from 'vitest'
import { mount } from '../../../test/mount'
import { SlotDrawer } from '../SlotDrawer'
import { slotRows } from '../rows'

const wire = (name: string) => ({ name, status: 'serving', model: 'qwen3', type: 'llm', group: 'chat', backend: 'vulkan', device: 'gpu-vulkan', provider: 'llama-server', profile: null, mem_mb: 1024, metrics: {} })
const [a, b] = slotRows([wire('agent'), wire('helper')])
const wait = () => act(async () => { await new Promise((r) => setTimeout(r, 20)) })
const button = (text: string) => [...document.body.querySelectorAll('button')].find((el) => el.textContent === text)

afterEach(() => {
  vi.unstubAllGlobals()
  document.body.innerHTML = ''
})

test.each([['straight from one slot to the other', false], ['closed in between', true]])('staged tuning does not follow to another slot: %s', async (_name, close) => {
  vi.stubGlobal('fetch', vi.fn(async () => new Response(JSON.stringify({ tune: {} }), { status: 200, headers: { 'content-type': 'application/json' } })))
  let show: (row: typeof a | null) => void = () => undefined
  function Host() {
    const [row, setRow] = useState<typeof a | null>(a)
    show = setRow
    return <SlotDrawer row={row} profiles={[]} backends={[]} onClose={() => undefined} onAction={() => undefined} onChangeProfile={() => undefined} onApplyTune={async () => undefined} />
  }
  const m = mount(<Host />)
  await wait()
  const input = document.body.querySelector<HTMLInputElement>('.slots-drawer input')
  if (!input) throw new Error('no tuning field')
  await act(async () => {
    Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value')?.set?.call(input, '16384')
    input.dispatchEvent(new Event('input', { bubbles: true }))
  })
  expect(button('Revert')).toBeDefined()

  if (close) await act(async () => show(null))
  await act(async () => show(b))
  await wait()
  expect(document.body.textContent).toContain('helper')
  expect(button('Revert')).toBeUndefined()
  expect(document.body.querySelector<HTMLInputElement>('.slots-drawer input')?.value).not.toBe('16384')
  m.unmount()
})
