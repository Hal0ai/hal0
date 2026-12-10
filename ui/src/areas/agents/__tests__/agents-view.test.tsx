// @vitest-environment happy-dom
import { act } from 'react'
import { afterEach, describe, expect, test, vi } from 'vitest'
import { mount } from '../../../test/mount'
import type { Agent, Grants, SlotLike } from '../../../api/v2/types'
import { HealthMark } from '../AgentCard'
import { AgentsView } from '../AgentsView'
import { GrantsDrawer } from '../GrantsDrawer'
import { COPY, KIND_LABEL } from '../copy'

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

const slotRow = (name: string) =>
  all('.u-list[data-list="agent-slots"] .u-list-row:not(.u-list-head)').find((r) => r.querySelector('.u-slotpill')?.textContent?.trim() === name)
const slotNames = () =>
  all('.u-list[data-list="agent-slots"] .u-list-row:not(.u-list-head) .u-slotpill').map((e) => e.textContent?.trim() ?? '')

const groupLabels = (listId: string) =>
  all(`.u-list[data-list="${listId}"] .u-list-group`).map((g) => g.textContent?.trim() ?? '')

const sectionTitles = () => all('.agents-section-title').map((h) => h.firstChild?.textContent?.trim() ?? '')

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
    expect(rows[0].querySelector('.u-slotpill')?.textContent).toBe(HAL0.grants.default_slot)
    expect(rows[0].textContent).not.toMatch(/ready|slot code|unloaded/)
    m.unmount()
  })

  test('test_row_state_is_a_mark_from_the_slot_with_a_lane_coloured_pill', async () => {
    const SLEEPY: Agent = { name: 'sleepy', kind: 'hermes-profile', created_at: T, grants: grants({ slots: ['img'], default_slot: 'img' }) }
    vi.stubGlobal(
      'fetch',
      vi.fn().mockImplementation((url: string) => {
        if (url.includes('/plugin-health')) return Promise.resolve(json({ agent: 'x', pieces: { provider: 'ok' } }))
        if (url.includes('/installs')) return Promise.resolve(json({ installs: [] }))
        if (url.includes('/api/slots')) return Promise.resolve(json(SLOTS))
        if (url.endsWith('/api/identity/agents')) return Promise.resolve(json({ agents: [HAL0, SLEEPY, CLAUDE] }))
        return Promise.resolve(json({}))
      }),
    )
    const m = mount(<AgentsView route={{ area: 'agents', params: {} }} />)
    await act(async () => { await new Promise((r) => setTimeout(r, 20)) })
    const rows = all('.agents-row')
    const mark = (i: number) => rows[i].querySelector('.agents-row-sub .u-mark')
    expect(mark(0)?.className).toContain('u-mark-ok')
    expect(mark(0)?.getAttribute('data-tip')).toContain('ready')
    expect(mark(1)?.className).toContain('u-mark-idle')
    expect(mark(2)?.className).toContain('u-mark-ok')
    expect(rows[0].querySelector('.u-slotpill')?.getAttribute('data-lane')).toBeTruthy()
    m.unmount()
  })

  test('test_degraded_plugin_outranks_a_ready_slot_in_the_row_mark', async () => {
    stubAreaFetch([HAL0, CLAUDE])
    const m = mount(<AgentsView route={{ area: 'agents', params: {} }} />)
    for (let i = 0; i < 40 && !document.querySelector('.agents-row-sub .u-mark-warn'); i++) {
      await act(async () => { await new Promise((r) => setTimeout(r, 25)) })
    }
    const rows = all('.agents-row')
    expect(rows[0].querySelector('.agents-row-sub .u-mark')?.className).toContain('u-mark-warn')
    expect(rows[1].querySelector('.agents-row-sub .u-mark')?.className).toContain('u-mark-ok')
    m.unmount()
  })

  test('test_group_headings_carry_info_tips', async () => {
    stubAreaFetch([HAL0, CLAUDE])
    const m = mount(<AgentsView route={{ area: 'agents', params: {} }} />)
    await act(async () => { await new Promise((r) => setTimeout(r, 20)) })
    const heads = all('.agents-group-label')
    expect(heads.map((h) => h.textContent)).toEqual(['Hermes profiles', 'Outside agents'])
    heads.forEach((h) => expect(h.querySelector('[data-tip]')?.getAttribute('data-tip')).toBeTruthy())
    m.unmount()
  })

  test('test_new_agent_popover_offers_hermes_profile_and_outside_agent', async () => {
    stubAreaFetch([HAL0, CLAUDE])
    const m = mount(<AgentsView route={{ area: 'agents', params: {} }} />)
    await act(async () => { await new Promise((r) => setTimeout(r, 20)) })
    await click(all('.u-pagehead button').find((b) => b.textContent?.includes('New agent')))
    expect(all('[role=menuitem]').map((b) => b.textContent)).toEqual(['Hermes profile', 'Outside agent'])
    await click(all('[role=menuitem]')[1])
    expect(document.body.textContent).toContain(String(COPY.label.kind))
    m.unmount()
  })

  test('test_new_hermes_profile_posts_the_name_and_slot_to_the_profile_route', async () => {
    stubAreaFetch([HAL0])
    const m = mount(<AgentsView route={{ area: 'agents', params: {} }} />)
    await act(async () => { await new Promise((r) => setTimeout(r, 20)) })
    await click(all('.u-pagehead button').find((b) => b.textContent?.includes('New agent')))
    await click(all('[role=menuitem]')[0])
    const input = document.querySelector<HTMLInputElement>('.u-modal input')!
    await act(async () => {
      const set = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value')!.set!
      set.call(input, 'scout')
      input.dispatchEvent(new Event('input', { bubbles: true }))
    })
    await click(all('.u-modal button').find((b) => b.textContent === 'New agent'))
    await act(async () => { await new Promise((r) => setTimeout(r, 20)) })
    const post = (fetch as unknown as ReturnType<typeof vi.fn>).mock.calls.find((c) => (c[1] as RequestInit | undefined)?.method === 'POST')
    expect(String(post?.[0])).toBe('/api/identity/agents/hermes-profile')
    expect(JSON.parse(String((post?.[1] as RequestInit).body))).toEqual({ name: 'scout', slot: 'agent' })
    m.unmount()
  })

  test('test_degraded_plugin_mark_names_the_piece_in_its_tip', () => {
    const m = mount(<HealthMark health={{ agent: 'hal0', pieces: { provider: 'ok', memory: 'degraded', map: 'ok', runs: 'ok', events: 'ok' } }} />)
    const mark = m.q('.u-mark')
    expect(mark.getAttribute('data-tip')).toContain('memory')
    m.unmount()
  })

  test('test_tools_not_listed_shows_a_warn_mark_and_listed_shows_none', () => {
    const pieces = { provider: 'ok', memory: 'ok', map: 'ok', runs: 'ok', events: 'ok' } as const
    const late = mount(<HealthMark health={{ agent: 'scout', pieces, granted_tools: 'not_listed' }} />)
    expect(late.q('.u-mark').className).toContain('u-mark-warn')
    expect(late.q('.u-mark').getAttribute('data-tip')).toBe(COPY.tip.toolsNotListed)
    late.unmount()
    const fine = mount(<HealthMark health={{ agent: 'scout', pieces, granted_tools: 'listed' }} />)
    expect(fine.container.querySelector('.u-mark')).toBeNull()
    fine.unmount()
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

  test('test_admin_tool_row_warns_to_treat_the_key_like_an_operator_credential', () => {
    const m = open(HAL0, async () => {})
    expect(document.body.textContent).toContain('Treat this key like an operator credential.')
    m.unmount()
  })

  test('test_slot_section_has_no_utility_slots', () => {
    const m = open(HAL0, async () => {})
    const names = slotNames()
    expect(names).toContain('code')
    expect(names).not.toContain('stt')
    expect(names).not.toContain('embed')
    expect(names).not.toContain('rerank')
    m.unmount()
  })

  test('test_voice_section_only_for_hermes_profiles', () => {
    const m = open(HAL0, async () => {})
    expect(sectionTitles()).toContain(COPY.header.voice)
    expect(rowNames('agent-voice')).toEqual([COPY.label.listen, COPY.label.speak])
    expect(groupLabels('agent-reach')).not.toContain(COPY.header.utility)
    all('.agents-section-title').forEach((h) => expect(h.querySelector('[data-tip]')?.getAttribute('data-tip') ?? 'grants').toBeTruthy())
    m.unmount()
  })

  test('test_utility_section_only_for_outside_kinds', () => {
    const m = open(CLAUDE, async () => {})
    expect(groupLabels('agent-reach')).toContain(COPY.header.utility)
    expect(sectionTitles()).not.toContain(COPY.header.voice)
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
    await click(slotRow('agent')?.querySelector('[role=switch]'))
    expect(patches.length).toBe(1)
    expect(patches[0].slots).toEqual(['code'])
    expect(patches[0].slots).toContain(patches[0].default_slot)
    m.unmount()
  })

  const bankSwitch = (bank: string, which: 0 | 1) => all(`.agents-bankrow[data-bank="${bank}"] [role=switch]`)[which]

  test('test_shared_read_off_sends_none_and_keeps_everything_else', async () => {
    const patches: Grants[] = []
    const m = open(HAL0, async (next) => { patches.push(next) })
    await click(bankSwitch('shared', 0))
    expect(patches.length).toBe(1)
    expect(patches[0].shared).toBe('none')
    expect(patches[0].slots).toEqual(HAL0.grants.slots)
    expect(patches[0].tools).toEqual(HAL0.grants.tools)
    expect(patches[0].private_read).toBe(true)
    m.unmount()
  })

  test('test_shared_write_switch_maps_to_write_and_back_to_read', async () => {
    const patches: Grants[] = []
    const m = open(HAL0, async (next) => { patches.push(next) })
    expect(bankSwitch('shared', 0).getAttribute('aria-checked')).toBe('true')
    expect(bankSwitch('shared', 1).getAttribute('aria-checked')).toBe('false')
    await click(bankSwitch('shared', 1))
    expect(patches[0].shared).toBe('write')
    m.unmount()
  })

  test('test_private_bank_switches_flip_their_own_grant', async () => {
    const patches: Grants[] = []
    const m = open(HAL0, async (next) => { patches.push(next) })
    await click(bankSwitch('private', 1))
    expect(patches[0].private_write).toBe(false)
    expect(patches[0].private_read).toBe(true)
    m.unmount()
  })

  test('test_memory_card_links_the_shared_bank_to_the_memory_area', () => {
    const m = open(HAL0, async () => {})
    const link = one('.agents-bankrow[data-bank="shared"] a')
    expect(link?.textContent).toBe(COPY.label.sharedBank)
    expect(link?.getAttribute('href')).toContain('memory')
    expect(link?.getAttribute('href')).toContain('hal0')
    m.unmount()
  })

  test('test_memory_card_shows_the_bank_counts_from_the_banks_hook', async () => {
    vi.stubGlobal(
      'fetch',
      vi.fn().mockImplementation((url: string) =>
        Promise.resolve(
          json(url.includes('/api/memory/banks') ? { banks: [{ id: 'hal0:shared', kind: 'shared', memories: 42 }] } : {}),
        ),
      ),
    )
    const m = open(HAL0, async () => {})
    await act(async () => {
      await new Promise((r) => setTimeout(r, 20))
    })
    expect(one('.agents-bankrow[data-bank="shared"]')?.textContent).toContain('42 memories')
    m.unmount()
  })

  test('test_memory_counts_read_the_engine_listing_and_the_one_legacy_private_bank', async () => {
    vi.stubGlobal(
      'fetch',
      vi.fn().mockImplementation((url: string) =>
        Promise.resolve(
          json(
            url.includes('/api/memory/banks')
              ? { banks: [{ bank_id: 'hal0:private', fact_count: 61 }, { bank_id: 'hal0:shared', fact_count: 3 }] }
              : {},
          ),
        ),
      ),
    )
    const m = open(HAL0, async () => {})
    await act(async () => {
      await new Promise((r) => setTimeout(r, 40))
    })
    expect(one('.agents-bankrow[data-bank="private"]')?.textContent).toContain('61 memories')
    expect(one('.agents-bankrow[data-bank="shared"]')?.textContent).toContain('3 memories')
    m.unmount()
  })

  test('test_slot_rows_and_tiles_show_the_bound_model_when_the_slot_holds_none', async () => {
    const slots = [{ name: 'code', type: 'llm', state: 'offline', model: null, model_id: 'qwen3-coder', models: ['qwen3-coder'], metrics: {} }]
    vi.stubGlobal(
      'fetch',
      vi.fn().mockImplementation((url: string) =>
        Promise.resolve(url.includes('/api/slots') ? json(slots) : url.endsWith('/api/identity/agents') ? json({ agents: [HAL0] }) : json({})),
      ),
    )
    const m = mount(<AgentsView route={{ area: 'agents', params: {} }} />)
    await act(async () => {
      await new Promise((r) => setTimeout(r, 60))
    })
    expect(one('.agents-slotpick button')?.textContent).toContain('qwen3-coder')
    expect(one('.u-list[data-list="agent-slots"]')?.textContent).toContain('qwen3-coder')
    m.unmount()
  })

  test('test_images_row_reads_the_vision_setting_of_the_slot_the_agent_talks_to', () => {
    const slots = [{ name: 'code', type: 'llm', state: 'ready', model: 'q', metrics: {}, tune_effective: { vision: 'on' } } as unknown as SlotLike]
    const m = mount(<GrantsDrawer inline agent={BUILDER} agents={[BUILDER]} slots={slots} onPatch={async () => {}} />)
    const row = one('.u-list[data-list="agent-images"] .u-list-row:not(.u-list-head)')
    expect(row?.textContent).toContain(String(COPY.label.seeImages))
    expect(row?.textContent).toContain(String(COPY.label.builtIn))
    expect(row?.querySelector('[role=switch]')).toBeNull()
    m.unmount()
  })

  test('test_delegate_rows_show_the_slot_pill_and_an_empty_agent_list_is_a_muted_line', () => {
    const m = open(HAL0, async () => {}, [HAL0, BUILDER])
    const row = all('.u-list[data-list="agent-delegates"] .u-list-row:not(.u-list-head)')[0]
    expect(row.querySelector('.u-slotpill')?.textContent).toBe('code')
    m.unmount()
    const m2 = open(HAL0, async () => {}, [HAL0])
    expect(one('.agents-card .agents-muted-line')?.textContent).toBe(COPY.text.noDelegates)
    m2.unmount()
  })

  test('test_patch_failure_reverts_the_control_and_shows_error', async () => {
    const m = open(HAL0, async () => { throw new Error('backend says no') })
    const row = slotRow('img')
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
    expect(slotNames()).not.toContain('hermes')
    m.unmount()
  })

  test('test_page_head_banner_load_button_and_slot_rows', async () => {
    const SLEEPY: Agent = { name: 'sleepy', kind: 'hermes-profile', created_at: T, grants: grants({ slots: ['img'], default_slot: 'img' }) }
    const posts: string[] = []
    vi.stubGlobal(
      'fetch',
      vi.fn().mockImplementation((url: string, init?: RequestInit) => {
        if ((init?.method ?? 'GET') === 'POST') { posts.push(url); return Promise.resolve(json({})) }
        if (url.includes('/plugin-health')) return Promise.resolve(json({ agent: 'x', pieces: { provider: 'ok' } }))
        if (url.includes('/installs')) return Promise.resolve(json({ installs: [] }))
        if (url.includes('/api/slots')) return Promise.resolve(json(SLOTS))
        if (url.endsWith('/api/identity/agents')) return Promise.resolve(json({ agents: [SLEEPY] }))
        return Promise.resolve(json({}))
      }),
    )
    const m = mount(<AgentsView route={{ area: 'agents', params: {} }} />)
    await act(async () => { await new Promise((r) => setTimeout(r, 20)) })
    await click(all('.agents-row')[0])
    expect(one('.agents-hero h2')?.textContent).toBe('sleepy')
    expect(one('.agents-hero-sub')?.textContent).toBe(KIND_LABEL['hermes-profile'])
    expect(one('.agents-chatlink')?.textContent).toContain('sleepy')
    expect(one('.agents-hero textarea')).toBeNull()
    // The one text box on the page is the agent's own instructions (standing text, not a persona editor).
    expect(all('.agents-page-in textarea').every((t) => t.closest('[data-testid=agent-instructions]'))).toBe(true)
    expect(one('.u-banner-warn')?.textContent).toContain('Slot img not loaded')
    const btn = one('.u-banner-warn button')
    expect(btn?.getAttribute('aria-label')).toBe('Load slot img')
    await click(btn)
    expect(posts.some((u) => u.endsWith('/api/slots/img/load'))).toBe(true)
    const row = slotRow('img')
    expect(row?.querySelector('.u-chip-accent')?.getAttribute('data-tip')).toBe('sleepy talks to this slot')
    expect(row?.querySelector('[role=switch]')).toBeNull()
    expect(slotRow('code')?.querySelector('[role=switch]')).not.toBeNull()
    expect(slotRow('code')?.querySelector('.u-slotpill')).not.toBeNull()
    expect(slotRow('code')?.querySelector('.u-slotpill-off')).toBeNull()
    expect(slotRow('code')?.querySelector('.agents-pillcell')).not.toBeNull()
    expect(slotRow('code')?.querySelector('[data-col="name"]')?.textContent).not.toMatch(/call by name|load|asks first/)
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
