// @vitest-environment happy-dom
import { act } from 'react'
import { afterEach, beforeEach, describe, expect, test, vi } from 'vitest'
import type { Agent } from '../../../api/v2/types'
import { mount } from '../../../test/mount'
import { SlotsModelsView } from '../SlotsModelsView'
import { SlotsTab } from '../SlotsTab'
import { slotRows } from '../rows'

const wire = (over: Record<string, unknown> = {}) => ({
  name: 'agent',
  status: 'serving',
  model: 'qwen3-8b-q4',
  type: 'llm',
  group: 'chat',
  backend: 'vulkan',
  device: 'gpu-vulkan',
  provider: 'llama-server',
  profile: 'agent',
  mem_mb: 1024,
  metrics: { tokens_per_sec: 42.5, ctx: 32768 },
  ...over,
})

const agent = (name: string, slots: string[]): Agent => ({
  name,
  kind: 'hermes-profile',
  created_at: '2026-12-08T09:00:00Z',
  grants: { slots, default_slot: slots[0] ?? '', shared: 'read', private_read: true, private_write: false, tools: [], may_run: [] },
})

const GB = 1024 ** 3

function tab(rows = slotRows([wire(), wire({ name: 'stt', type: 'transcription', group: 'speech' })])) {
  return mount(<SlotsTab rows={rows} pending={null} onAction={() => undefined} onOpen={() => undefined} onCreate={() => undefined} memory={null} onOpenMemory={() => undefined} />)
}

/** The buttons a row shows beside its state, without the row menu: Load on an unloaded slot with a model, Unload and Restart on a loaded one. */
const rowIcons = (m: ReturnType<typeof tab>) => m.all('[data-col=actions] .u-iconbtn').map((b) => (b.getAttribute('aria-label') ?? '').split(' ')[0])

describe('slots tab', () => {
  test('test_tabs_follow_route_and_show_counts', async () => {
    const payloads: Record<string, unknown> = {
      '/api/slots': [wire(), wire({ name: 'code' })],
      '/api/identity/agents': [agent('hal0', ['agent'])],
      '/api/models': { models: [{ id: 'qwen3-8b-q4', name: 'Qwen3 8B', size_bytes: 1024, capabilities: ['chat'] }] },
      '/api/profiles': [{ name: 'agent', seed: true, runtime_family: 'llama-server', runner: 'standard' }],
      '/api/runner-images': { images: [], families: [] },
      '/api/hardware': { vram_total_mb: 65536 },
    }
    vi.stubGlobal(
      'fetch',
      vi.fn(async (url: string) => {
        const path = new URL(url, 'http://box.example').pathname
        return new Response(JSON.stringify(payloads[path] ?? []), { status: 200, headers: { 'Content-Type': 'application/json' } })
      }),
    )
    const seed: [string[], unknown][] = [
      [['slots'], payloads['/api/slots']],
      [['agents'], payloads['/api/identity/agents']],
      [['models'], payloads['/api/models']],
      [['profiles'], payloads['/api/profiles']],
      [['runner-images'], payloads['/api/runner-images']],
      [['hardware'], payloads['/api/hardware']],
    ]
    const m = mount(<SlotsModelsView route={{ area: 'slots', tab: 'slots', params: {} }} />, { queryData: seed })
    await act(async () => {
      await new Promise((r) => setTimeout(r, 0))
    })
    const tabs = m.all('[role=tab]')
    expect(tabs.map((t) => t.textContent)).toEqual(['Slots2', 'Models', 'Profiles1', 'Backends'])
    expect(tabs.map((t) => t.querySelector('.u-tab-count')?.textContent)).toEqual(['2', undefined, '1', undefined])
    expect(tabs[0].getAttribute('aria-selected')).toBe('true')
    m.unmount()

    const other = mount(<SlotsModelsView route={{ area: 'slots', tab: 'models', params: {} }} />, { queryData: seed })
    await act(async () => {
      await new Promise((r) => setTimeout(r, 0))
    })
    expect(other.all('[role=tab]')[1].getAttribute('aria-selected')).toBe('true')
    other.unmount()
  })

  test('test_two_groups_share_one_grid', () => {
    const m = tab()
    expect(m.all('.u-list')).toHaveLength(2)
    expect(m.all('.slots-grp')).toHaveLength(2)
    expect(m.all('.u-list-row[data-list=slots]:not(.u-list-head)')).toHaveLength(2)
    m.unmount()
  })

  test('test_state_mark_and_no_state_word', () => {
    const m = tab()
    expect(m.q('.u-list-row[data-list=slots] [role=cell][data-col=state] .u-mark')).toBeTruthy()
    for (const row of m.all('.u-list-row[data-list=slots]')) {
      expect(row.textContent ?? '').not.toMatch(/\b(loaded|unloaded|loading|serving|offline|ready|error)\b/i)
    }
    m.unmount()
  })

  test('test_failed_slot_tip_carries_reason', () => {
    const m = tab(slotRows([wire({ name: 'fast', status: 'error', metadata: { error: 'The model file is missing' } })]))
    expect(m.q('[role=cell][data-col=state] .u-mark').getAttribute('data-tip')).toContain('The model file is missing')
    m.unmount()
  })

  test('test_agents_cell_empty_when_no_caller', () => {
    const m = tab(slotRows([wire()], []))
    expect(m.q('[role=cell][data-col=agents]').textContent).toBe('')
    expect(m.q('[role=cell][data-col=agents]').getAttribute('data-tip')).toContain('no callers')
    const withCaller = tab(slotRows([wire()], [agent('hal0', ['agent'])]))
    expect(withCaller.q('[role=cell][data-col=agents]').textContent).toBe('H')
    expect(withCaller.q('[role=cell][data-col=agents] [data-tip]').getAttribute('data-tip')).toBe('hal0')
    m.unmount()
    withCaller.unmount()
  })

  test('test_address_is_in_the_pill_tip_not_under_it', () => {
    const m = tab()
    expect(m.q('[role=cell][data-col=slot] .u-slotpill').getAttribute('data-tip')).toBe('hal0/agent')
    expect(m.q('[role=cell][data-col=slot]').textContent).toBe('agent')
    m.unmount()
  })

  test('test_first_run_shows_one_loading_slot', () => {
    const m = tab(slotRows([wire({ name: 'agent', status: 'warming' })]))
    expect(m.q('[role=cell][data-col=state] .u-mark').className).toContain('u-mark-live')
    expect(rowIcons(m)).toEqual([])
    m.unmount()
  })

  test('test_menu_items_depend_on_state', async () => {
    const m = tab(slotRows([wire({ status: 'ready' })]))
    await m.click('[data-col=more] .u-menu .u-iconbtn')
    const items = m.all('[role=menuitem]').map((b) => b.textContent)
    expect(items).toContain('Unload')
    expect(items).toContain('Restart')
    expect(items).not.toContain('Load')
    m.unmount()
  })

  test('test_row_action_icons_follow_state', () => {
    const cases: { slot: Record<string, unknown>; expect: string[] }[] = [
      { slot: { status: 'offline' }, expect: ['Load'] },
      { slot: { status: 'ready' }, expect: ['Unload', 'Restart'] },
      { slot: { status: 'warming' }, expect: [] },
      { slot: { status: 'error' }, expect: [] },
      { slot: { status: 'offline', model: null }, expect: [] },
    ]
    for (const c of cases) {
      const m = tab(slotRows([wire(c.slot)]))
      expect(rowIcons(m)).toEqual(c.expect)
      m.unmount()
    }
  })
})

afterEach(() => {
  vi.unstubAllGlobals()
})

describe('model drawer', () => {
  test('test_drawer_names_the_memory_slot_like_the_list_does', async () => {
    const slots = [wire(), wire({ name: 'memory', model: 'qwen3-1.7b-q4', status: 'serving' })]
    const models = { models: [{ id: 'qwen3-1.7b-q4', name: 'Qwen3 1.7B', size_bytes: 1024, capabilities: ['chat'] }] }
    const m = mount(<SlotsModelsView route={{ area: 'slots', tab: 'models', params: {} }} />, {
      queryData: [
        [['slots'], slots],
        [['agents'], []],
        [['models'], models],
        [['profiles'], []],
        [['runner-images'], { images: [], families: [] }],
        [['hardware'], { vram_total_mb: 65536 }],
      ],
    })
    await act(async () => {
      await new Promise((r) => setTimeout(r, 0))
    })
    const row = m.all('.u-list-row[data-list=models]:not(.u-list-head)').find((r) => (r.textContent ?? '').includes('Qwen3 1.7B'))
    expect(row?.textContent).toContain('memory')
    await act(async () => {
      row?.dispatchEvent(new MouseEvent('click', { bubbles: true, cancelable: true }))
    })
    const drawer = document.body.querySelector('.u-drawer')?.textContent ?? ''
    expect(drawer).toContain('memory')
    expect(drawer).not.toContain('No slot uses it')
    expect(drawer).not.toContain('Delete is off')
    m.unmount()
  })
})

describe('slot drawer', () => {
  test('test_drawer_has_footer_actions_swap_and_profile_change', async () => {
    const { SlotDrawer } = await import('../SlotDrawer')
    const calls: string[] = []
    const row = slotRows([wire()])[0]
    const m = mount(<SlotDrawer row={row} profiles={[]} backends={[]} onClose={() => undefined} onAction={(a) => calls.push(a.kind)} onChangeProfile={() => calls.push('profile')} onApplyTune={async () => undefined} />)
    const labels = Array.from(document.body.querySelectorAll('.u-drawer button')).map((b) => b.textContent || b.getAttribute('aria-label'))
    for (const l of ['Swap', 'Change', 'Unload', 'Restart', 'Rename', 'Delete']) expect(labels).toContain(l)
    const click = (t: string) => (Array.from(document.body.querySelectorAll('.u-drawer button')).find((b) => (b.textContent || b.getAttribute('aria-label')) === t) as HTMLElement).click()
    click('Unload')
    click('Change')
    expect(calls).toEqual(['unload', 'profile'])
    m.unmount()
  })
  test('test_delete_model_in_use_warns_names_slots_and_needs_the_id_typed', async () => {
    const calls: string[] = []
    vi.stubGlobal('fetch', vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      calls.push(`${init?.method ?? 'GET'} ${String(input)}`)
      return new Response('{}', { status: 200, headers: { 'Content-Type': 'application/json' } })
    }))
    const models = { models: [{ id: 'held-model', name: 'Held', size_bytes: 2048, capabilities: ['chat'] }] }
    const held = { name: 'memory', status: 'offline', model: 'held-model', type: 'llm', group: 'utility', backend: 'cpu', device: 'cpu', provider: 'llama-server', metrics: {} }
    const m = mount(<SlotsModelsView route={{ area: 'slots', tab: 'models', params: {} }} />, {
      queryData: [[['slots'], [held]], [['agents'], []], [['models'], models], [['profiles'], []], [['runner-images'], { images: [], families: [] }], [['hardware'], { vram_total_mb: 65536 }]],
    })
    for (let i = 0; i < 20 && m.all('.slots-acts .u-iconbtn').length === 0; i++) {
      await act(async () => {
        await new Promise((r) => setTimeout(r, 10))
      })
    }
    const del = m.all('.slots-acts .u-iconbtn').find((b) => b.getAttribute('aria-label') === 'Delete') as HTMLElement
    expect(del.hasAttribute('disabled')).toBe(false)
    await act(async () => {
      del.dispatchEvent(new MouseEvent('click', { bubbles: true, cancelable: true }))
    })
    const modal = document.body.querySelector('.u-modal') as HTMLElement
    expect(modal.textContent).toContain('Slots using it move to empty: memory.')
    const go = () => [...modal.querySelectorAll('button')].find((b) => b.textContent === 'Delete') as HTMLButtonElement
    expect(go().disabled).toBe(true)
    const input = modal.querySelector('input:not([type=checkbox])') as HTMLInputElement
    await act(async () => {
      const set = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value')?.set
      set?.call(input, 'held-model')
      input.dispatchEvent(new Event('input', { bubbles: true }))
    })
    expect(go().disabled).toBe(false)
    await act(async () => {
      go().click()
      await new Promise((r) => setTimeout(r, 0))
    })
    expect(calls.some((c) => c.startsWith('DELETE') && c.includes('/api/models/held-model'))).toBe(true)
    m.unmount()
  })
  test('test_delete_model_dialog_offers_keep_files_and_sends_delete_files', async () => {
    const calls: string[] = []
    vi.stubGlobal('fetch', vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      calls.push(`${init?.method ?? 'GET'} ${String(input)}`)
      return new Response('{}', { status: 200, headers: { 'Content-Type': 'application/json' } })
    }))
    const models = { models: [{ id: 'old-model', name: 'Old Model', size_bytes: 2048, path: '/srv/models/old/old.gguf', capabilities: ['chat'] }] }
    const m = mount(<SlotsModelsView route={{ area: 'slots', tab: 'models', params: {} }} />, {
      queryData: [[['slots'], []], [['agents'], []], [['models'], models], [['profiles'], []], [['runner-images'], { images: [], families: [] }], [['hardware'], { vram_total_mb: 65536 }]],
    })
    for (let i = 0; i < 20 && m.all('.slots-acts .u-iconbtn').length === 0; i++) {
      await act(async () => {
        await new Promise((r) => setTimeout(r, 10))
      })
    }
    const del = m.all('.slots-acts .u-iconbtn').find((b) => b.getAttribute('aria-label') === 'Delete') as HTMLElement
    await act(async () => {
      del.dispatchEvent(new MouseEvent('click', { bubbles: true, cancelable: true }))
    })
    const modal = document.body.querySelector('.u-modal') as HTMLElement
    expect(modal.textContent).toContain('/srv/models/old/old.gguf')
    expect(modal.textContent).toContain('Removes the model file plus any shards and vision sidecar.')
    const box = modal.querySelector('input[type=checkbox]') as HTMLInputElement
    expect(box.checked).toBe(true)
    await act(async () => {
      box.click()
    })
    expect(modal.textContent).toContain('Only the registry entry is removed.')
    const go = [...modal.querySelectorAll('button')].find((b) => b.textContent === 'Delete') as HTMLElement
    await act(async () => {
      go.click()
      await new Promise((r) => setTimeout(r, 0))
    })
    expect(calls.some((c) => c.startsWith('DELETE') && c.includes('delete_files=false'))).toBe(true)
    m.unmount()
  })
})
