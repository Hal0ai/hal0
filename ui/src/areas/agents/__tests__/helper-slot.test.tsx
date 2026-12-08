// @vitest-environment happy-dom
import { act } from 'react'
import { describe, expect, test } from 'vitest'
import { mount } from '../../../test/mount'
import type { SlotLike } from '../../../api/v2/types'
import { HelperSlot } from '../HelperSlot'

const SLOTS: SlotLike[] = [
  { name: 'agent', type: 'llm', group: 'chat', device: 'cuda', model: 'a', state: 'ready', metrics: {} },
  { name: 'small', type: 'llm', group: 'chat', device: 'cuda', model: 'b', state: 'ready', metrics: {} },
  { name: 'embed', type: 'embedding', group: 'embed', device: 'cuda', model: 'c', state: 'ready', metrics: {} },
]

describe('the helper slot row', () => {
  test('test_offers_automatic_each_text_slot_and_off', () => {
    const m = mount(<HelperSlot slots={SLOTS} />, { queryData: [[['settings'], { agents: { helper_slot: '' } }]] })
    const values = m.all('select option').map((o) => (o as HTMLOptionElement).value)
    expect(values).toEqual(['', 'agent', 'small', 'off'])
    m.unmount()
  })

  test('test_shows_the_saved_choice', async () => {
    const m = mount(<HelperSlot slots={SLOTS} />, { queryData: [[['settings'], { agents: { helper_slot: 'small' } }]] })
    await act(async () => {})
    expect((m.q('select') as HTMLSelectElement).value).toBe('small')
    m.unmount()
  })
})
