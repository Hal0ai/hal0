// @vitest-environment happy-dom
import { act } from 'react'
import { afterEach, describe, expect, test, vi } from 'vitest'
import { mount } from '../../../test/mount'
import type { Agent, Grants, SlotLike } from '../../../api/v2/types'
import { HealthMark } from '../AgentCard'
import { AgentsView } from '../AgentsView'
import { GrantsDrawer } from '../GrantsDrawer'
import { COPY } from '../copy'

const T = '2026-12-08T09:00:00Z'

const grants = (over: Partial<Grants> = {}): Grants => ({
  slots: ['agent', 'code'],
  default_slot: 'code',
  shared: 'read',
  private_read: true,
  private_write: true,
  tools: ['hal0-memory'],
  may_run: [],
  ...over,
})

const HAL0: Agent = { name: 'hal0', kind: 'hermes-profile', created_at: T, grants: grants() }
const BUILDER: Agent = { name: 'builder', kind: 'hermes-profile', created_at: T, grants: grants({ slots: ['code'], default_slot: 'code', may_run: ['hal0'] }) }
const CLAUDE: Agent = { name: 'claude-code', kind: 'claude-code', created_at: T, grants: grants({ slots: ['code'], default_slot: 'code' }) }

const SLOTS: SlotLike[] = [
  { name: 'agent', type: 'llm', group: 'chat', device: 'cuda', model: 'qwen3-8b', state: 'ready', metrics: {} },
  { name: 'code', type: 'llm', group: 'chat', device: 'vulkan', model: 'qwen3-coder-30b', state: 'ready', metrics: {} },
  { name: 'img', type: 'image', group: 'img', device: 'cuda', model: 'flux.1-dev', state: 'stopped', metrics: {} },
  { name: 'stt', type: 'transcription', group: 'voice', device: 'cuda', model: 'whisper-large-v3', state: 'ready', metrics: {} },
  { name: 'tts', type: 'tts', group: 'voice', device: 'cuda', model: 'kokoro-82m', state: 'ready', metrics: {} },
  { name: 'embed', type: 'embedding', group: 'embed', device: 'cuda', model: 'bge-m3', state: 'ready', metrics: {} },
  { name: 'rerank', type: 'reranking', group: 'embed', device: 'cuda', model: 'bge-reranker', state: 'ready', metrics: {} },
]

const json = (body: unknown) => new Response(JSON.stringify(body), { headers: { 'Content-Type': 'application/json' } })

const all = (sel: string) => [...document.querySelectorAll<HTMLElement>(sel)]
const one = (sel: string) => document.querySelector<HTMLElement>(sel)
const click = async (el: Element | null | undefined) => {
  if (!el) throw new Error('click: no element')
  await act(async () => {
    el.dispatchEvent(new MouseEvent('click', { bubbles: true, cancelable: true }))
  })
}

const rowByName = (listId: string, name: string) =>
  all(`.u-list[data-list="${listId}"] .u-list-row:not(.u-list-head)`).find(
    (r) => (r.querySelector('[data-col="name"] .agents-reach-title') ?? r.querySelector('[data-col="name"]'))?.textContent?.trim() === name,
  )

const groupLabels = (listId: string) =>
  all(`.u-list[data-list="${listId}"] .u-list-group`).map((g) => g.textContent?.trim() ?? '')

const rowNames = (listId: string) =>
  all(`.u-list[data-list="${listId}"] .u-list-row:not(.u-list-head) [data-col="name"]`).map((c) => c.querySelector('.agents-reach-title')?.textContent?.trim() ?? c.textContent?.trim() ?? '')

const stubAreaFetch = (agents: Agent[]) => {
  vi.stubGlobal(
    'fetch',
    vi.fn().mockImplementation((url: string, init?: RequestInit) => {
      const method = init?.method ?? 'GET'
      if (method !== 'GET') return Promise.resolve(json({}))
      if (url.includes('/plugin-health')) {
        return Promise.resolve(json({ agent: 'hal0', pieces: { provider: 'ok', memory: 'degraded', map: 'ok', runs: 'ok', events: 'ok' } }))
      }
      if (url.includes('/installs')) return Promise.resolve(json({ installs: [] }))
      if (url.includes('/api/slots')) return Promise.resolve(json(SLOTS))
      if (url.endsWith('/api/identity/agents')) return Promise.resolve(json({ agents }))
      return Promise.resolve(json({}))
    }),
  )
}

afterEach(() => {
  vi.unstubAllGlobals()
  document.body.innerHTML = ''
})

const SECTION = COPY.section ?? {}

describe('the agent list', () => {
  test('test_one_row_per_agent_in_its_group_with_the_slot_it_talks_to', async () => {
    stubAreaFetch([HAL0, BUILDER, CLAUDE])
    const m = mount(<AgentsView route={{ area: 'agents', params: {} }} />)
    await act(async () => { await new Promise((r) => setTimeout(r, 20)) })
    const rows = all('.agents-row')
    expect(rows.length).toBe(3)
    expect(all('.agents-list .agents-group-label').map((g) => g.textContent)).toEqual([String(SECTION.hermesGroup), String(SECTION.externalGroup)])
    expect(rows[0].textContent).toContain(`slot ${HAL0.grants.default_slot}`)
    m.unmount()
  })

  test('test_degraded_plugin_mark_names_the_piece_in_its_tip', () => {
    const m = mount(<HealthMark health={{ agent: 'hal0', pieces: { provider: 'ok', memory: 'degraded', map: 'ok', runs: 'ok', events: 'ok' } }} />)
    const mark = m.q('.u-mark')
    expect(mark.getAttribute('data-tip')).toContain('memory')
    m.unmount()
  })
})

describe('the grants drawer', () => {
  const open = (agent: Agent, onPatch: (next: Grants) => Promise<void>, agents: Agent[] = [HAL0, BUILDER, CLAUDE]) => {
    const m = mount(
      <GrantsDrawer
        agent={agent}
        agents={agents}
        slots={SLOTS}
        open
        onClose={() => {}}
        onPatch={onPatch}
      />,
    )
    return m
  }

  test('test_slot_section_has_no_utility_slots', () => {
    const m = open(HAL0, async () => {})
    const names = rowNames('agent-reach')
    expect(names).toContain('code')
    expect(names).not.toContain('stt')
    expect(names).not.toContain('embed')
    expect(names).not.toContain('rerank')
    m.unmount()
  })

  test('test_voice_section_only_for_hermes_profiles', () => {
    const m = open(HAL0, async () => {})
    expect(groupLabels('agent-reach')).toContain(COPY.header.voice)
    expect(groupLabels('agent-reach')).not.toContain(COPY.header.utility)
    m.unmount()
  })

  test('test_utility_section_only_for_outside_kinds', () => {
    const m = open(CLAUDE, async () => {})
    expect(groupLabels('agent-reach')).toContain(COPY.header.utility)
    expect(groupLabels('agent-reach')).not.toContain(COPY.header.voice)
    m.unmount()
  })

  test('test_delegates_list_excludes_the_agent_itself', () => {
    const m = open(HAL0, async () => {})
    const names = rowNames('agent-delegates')
    expect(names).toEqual(['builder', 'claude-code'])
    m.unmount()
  })

  test('test_default_slot_must_be_among_granted_slots', async () => {
    const patches: Grants[] = []
    const m = open(HAL0, async (next) => { patches.push(next) })
    await click(rowByName('agent-reach', 'agent')?.querySelector('[role=switch]'))
    expect(patches.length).toBe(1)
    expect(patches[0].slots).toEqual(['code'])
    expect(patches[0].slots).toContain(patches[0].default_slot)
    m.unmount()
  })

  test('test_shared_none_disables_nothing_else_but_sends_none', async () => {
    const patches: Grants[] = []
    const m = open(HAL0, async (next) => { patches.push(next) })
    const none = all('.u-seg-opt').find((b) => b.textContent?.trim() === COPY.label.none)
    await click(none)
    expect(patches.length).toBe(1)
    expect(patches[0].shared).toBe('none')
    expect(patches[0].slots).toEqual(HAL0.grants.slots)
    expect(patches[0].tools).toEqual(HAL0.grants.tools)
    expect(patches[0].private_read).toBe(true)
    m.unmount()
  })

  test('test_patch_failure_reverts_the_control_and_shows_error', async () => {
    const m = open(HAL0, async () => { throw new Error('backend says no') })
    const row = rowByName('agent-reach', 'img')
    const sw = row?.querySelector('[role=switch]')
    expect(sw?.getAttribute('aria-checked')).toBe('false')
    await click(sw)
    expect(sw?.getAttribute('aria-checked')).toBe('false')
    expect(one('.u-banner-err')?.textContent).toContain('backend says no')
    m.unmount()
  })
})

describe('agents page: wrong-data fixes', () => {
  const HERMES_ONLY: Agent = { name: 'hermes', kind: 'hermes-profile', created_at: T, grants: grants() }

  test('test_synthetic_agent_rows_are_not_offered_as_slots', async () => {
    vi.stubGlobal(
      'fetch',
      vi.fn().mockImplementation((url: string) => {
        if (url.includes('/installs')) return Promise.resolve(json({ installs: [] }))
        if (url.includes('/api/slots')) {
          return Promise.resolve(json([...SLOTS, { name: 'hermes', type: 'remote', model: 'x', state: 'ready', metrics: {}, _synthetic: true }]))
        }
        if (url.endsWith('/api/identity/agents')) return Promise.resolve(json({ agents: [HERMES_ONLY] }))
        return Promise.resolve(json({}))
      }),
    )
    const m = mount(<AgentsView route={{ area: 'agents', params: {} }} />)
    await act(async () => { await new Promise((r) => setTimeout(r, 20)) })
    expect(rowNames('agent-reach')).not.toContain('hermes')
    m.unmount()
  })

  test('test_default_chip_marks_the_first_hermes_profile_when_no_hal0_agent', async () => {
    stubAreaFetch([HERMES_ONLY, CLAUDE])
    const m = mount(<AgentsView route={{ area: 'agents', params: {} }} />)
    await act(async () => { await new Promise((r) => setTimeout(r, 20)) })
    const rows = all('.agents-row')
    expect(rows[0].textContent).toContain(String(COPY.label.default))
    expect(rows[1].textContent).not.toContain(String(COPY.label.default))
    m.unmount()
  })

  test('test_add_install_button_is_for_outside_agents_only', async () => {
    stubAreaFetch([HERMES_ONLY, CLAUDE])
    const m = mount(<AgentsView route={{ area: 'agents', params: {} }} />)
    await act(async () => { await new Promise((r) => setTimeout(r, 20)) })
    const addButtons = () => all('.agents-installs-head button').filter((b) => b.textContent?.includes(COPY.action.add))
    expect(addButtons().length).toBe(0)
    await click(all('.agents-row')[1])
    await act(async () => { await new Promise((r) => setTimeout(r, 20)) })
    expect(addButtons().length).toBe(1)
    m.unmount()
  })

  test('test_two_speech_slots_give_one_speak_row', () => {
    const slots = [...SLOTS, { name: 'tts2', type: 'tts', group: 'voice', device: 'cuda', model: 'qwen3-tts', state: 'stopped', metrics: {} } as SlotLike]
    const m = mount(<GrantsDrawer inline agent={CLAUDE} agents={[CLAUDE]} slots={slots} onPatch={async () => {}} />)
    const names = rowNames('agent-reach')
    expect(names.filter((n) => n === String(COPY.label.speak)).length).toBe(1)
    m.unmount()
  })
})
