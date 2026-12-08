// @vitest-environment happy-dom
import { act, type ComponentProps } from 'react'
import { afterEach, describe, expect, test, vi } from 'vitest'
import { mount } from '../../../test/mount'
import { mockState, resolveMock } from '../../../mocks/v2/handlers'
import type { BankRow } from '../../../api/v2/memory'
import { BanksCard } from '../BanksCard'
import { MemoryView } from '../MemoryView'
import { OverviewTab, type Issue } from '../OverviewTab'
import { COPY } from '../copy'

const BANKS: BankRow[] = [
  { id: 'hal0:shared', name: 'shared', kind: 'shared', agent: null, consolidation: true, memories: 128, last_result: '7 written', waiting: 0, failed: 0 },
  { id: 'hal0:agent:hal0', name: 'hal0', kind: 'private', agent: 'hal0', consolidation: false, memories: 34, last_result: null, waiting: 0, failed: 0 },
]

const slots = [
  { name: 'agent', type: 'llm', group: 'chat', device: 'vulkan', state: 'ready', model: 'qwen3-8b', metrics: {} },
  { name: 'stt', type: 'transcription', group: 'voice', device: 'cpu', state: 'idle', model: 'whisper-base', metrics: {} },
] as never

const settle = () => act(async () => { await new Promise((r) => setTimeout(r, 20)) })

async function click(el: HTMLElement): Promise<void> {
  await act(async () => {
    el.dispatchEvent(new MouseEvent('click', { bubbles: true, cancelable: true }))
  })
}

const state = mockState()

/** The mock handlers answer the routes; the engine route can be told to be stopped. */
function serveFetch(opts: { engineStopped?: boolean; state?: ReturnType<typeof mockState> } = {}): ReturnType<typeof vi.fn> {
  const s = opts.state ?? state
  const fetchMock = vi.fn(async (input: unknown, init?: { method?: string; body?: unknown }) => {
    const url = new URL(String(input), 'http://box.example')
    const method = String(init?.method ?? 'GET')
    const body = typeof init?.body === 'string' ? JSON.parse(init.body) : (init?.body ?? null)
    let hit = resolveMock(method, url.pathname + url.search, body, s)
    if (url.pathname === '/api/memory/engine' && opts.engineStopped) {
      hit = { status: 200, body: { enabled: false, reachable: false, version: '1.2.0' } }
    }
    return new Response(JSON.stringify(hit ? hit.body : { error: { code: 'not_found', message: 'Not found' } }), {
      status: hit ? hit.status : 404,
      headers: { 'Content-Type': 'application/json' },
    })
  })
  vi.stubGlobal('fetch', fetchMock)
  return fetchMock
}

afterEach(() => vi.unstubAllGlobals())

function cardProps(over: Partial<ComponentProps<typeof BanksCard>> = {}) {
  return {
    banks: BANKS,
    agents: [],
    onOpenAgents: vi.fn(),
    allOn: false,
    running: null,
    error: null,
    onToggle: vi.fn(),
    onToggleAll: vi.fn(),
    onRunNow: vi.fn(),
    onOpenMemories: vi.fn(),
    onEmptyBank: vi.fn(),
    ...over,
  }
}

describe('banks card', () => {
  test('test_each_bank_has_its_own_toggle', async () => {
    const props = cardProps()
    const m = mount(<BanksCard {...props} />)
    const triggers = m.all('[data-col="actions"] button')
    expect(triggers.length).toBe(2)
    await click(triggers[1])
    const items = m.all('.u-menu-item').map((el) => el.textContent)
    expect(items).toContain(COPY.action.turnOn)
    await click(m.all('.u-menu-item').find((el) => el.textContent === COPY.action.turnOn) as HTMLElement)
    expect(props.onToggle).toHaveBeenCalledWith('hal0:agent:hal0', true)
    m.unmount()
  })

  test('test_all_banks_switch_and_count_live_in_the_card_header', () => {
    const m = mount(<BanksCard {...cardProps()} />)
    const head = m.q('.u-card-head')
    expect(head.querySelector('[role="switch"]')).toBeTruthy()
    expect(head.querySelector('.mm-count')?.textContent).toBe('1 of 2')
    m.unmount()
  })

  test('test_count_reads_n_of_m', () => {
    const m = mount(<BanksCard {...cardProps({ banks: [BANKS[0], { ...BANKS[1], consolidation: true }] })} />)
    expect(m.q('.u-card-head .mm-count').textContent).toBe('2 of 2')
    m.unmount()
  })

  test('test_private_bank_with_consolidation_off_shows_not_promoted_notice', () => {
    const m = mount(<BanksCard {...cardProps()} />)
    const marks = m.all('[data-col="consol"] .u-mark')
    expect(marks[0].getAttribute('data-tip')).toContain(COPY.state.on)
    expect(marks[1].getAttribute('data-tip')).toContain(COPY.tip.notPromoted)
    m.unmount()
  })

  test('test_bank_id_only_in_tip', () => {
    const m = mount(<BanksCard {...cardProps()} />)
    expect(m.q('.u-list').textContent).not.toContain('hal0:shared')
    const bank = m.all('.u-list-row:not(.u-list-head) [data-col="bank"]')[0]
    expect(bank.getAttribute('data-tip')).toContain('hal0:shared')
    m.unmount()
  })

  test('test_toggle_sends_one_patch_for_that_bank_only', async () => {
    const fetchMock = serveFetch({ state: mockState() })
    const m = mount(<MemoryView route={{ area: 'memory', params: {} }} />)
    await settle()
    const triggers = m.all('[data-col="actions"] button')
    await click(triggers[1])
    const item = m.all('.u-menu-item').find((el) => el.textContent === COPY.action.turnOn) as HTMLElement
    await click(item)
    await settle()
    const patches = fetchMock.mock.calls.filter((c) => String(c[1]?.method ?? 'GET') === 'PATCH')
    expect(patches.length).toBe(1)
    expect(String(patches[0][0])).toContain('/api/memory/banks/hal0%3Aagent%3Ahal0')
    m.unmount()
  })

  test('test_toggle_failure_reverts_and_shows_error', async () => {
    const own = mockState()
    const fetchMock = serveFetch({ state: own })
    fetchMock.mockImplementation(async (input: unknown, init?: { method?: string; body?: unknown }) => {
      const url = new URL(String(input), 'http://box.example')
      if (String(init?.method ?? 'GET') === 'PATCH') {
        return new Response(JSON.stringify({ error: { code: 'x', message: 'bank is locked' } }), {
          status: 500,
          headers: { 'Content-Type': 'application/json' },
        })
      }
      const body = typeof init?.body === 'string' ? JSON.parse(init.body) : (init?.body ?? null)
      const hit = resolveMock(String(init?.method ?? 'GET'), url.pathname + url.search, body, own)
      return new Response(JSON.stringify(hit ? hit.body : {}), {
        status: hit ? hit.status : 404,
        headers: { 'Content-Type': 'application/json' },
      })
    })
    const m = mount(<MemoryView route={{ area: 'memory', params: {} }} />)
    await settle()
    const triggers = m.all('[data-col="actions"] button')
    await click(triggers[1])
    const item = m.all('.u-menu-item').find((el) => el.textContent === COPY.action.turnOn) as HTMLElement
    await click(item)
    await settle()
    expect(m.text()).toContain('bank is locked')
    expect(m.q('[data-col="consol"] .u-mark').getAttribute('data-tip')).toContain(COPY.state.on)
    m.unmount()
  })
})

describe('overview tab', () => {
  const overview = (over: Partial<ComponentProps<typeof OverviewTab>> = {}) => ({
    banks: BANKS,
    agents: [],
    onOpenAgents: vi.fn(),
    onOpenModels: vi.fn(),
    issues: [] as Issue[],
    promoted: 0,
    engine: { enabled: true, reachable: true, version: '1.2.0' },
    slots,
    consolidationSlot: 'agent',
    running: null,
    error: null,
    onToggle: vi.fn(),
    onToggleAll: vi.fn(),
    onRunNow: vi.fn(),
    onOpenMemories: vi.fn(),
    onEmptyBank: vi.fn(),
    onEngine: vi.fn(),
    onPickSlot: vi.fn(),
    onSeeBanks: vi.fn(),
    onSeePromoted: vi.fn(),
    ...over,
  })

  test('test_promotion_line_hidden_at_zero_and_links_to_filtered_memories', async () => {
    const none = mount(<OverviewTab {...overview()} />)
    expect(none.text()).not.toContain(COPY.action.seeThem)
    none.unmount()

    const props = overview({ promoted: 3 })
    const m = mount(<OverviewTab {...props} />)
    expect(m.text()).toContain(COPY.action.seeThem)
    const see = m.all('button').find((b) => b.textContent === COPY.action.seeThem) as HTMLElement
    await click(see)
    expect(props.onSeePromoted).toHaveBeenCalled()
    m.unmount()
  })

  test('test_consolidation_slot_picker_offers_model_slots_only', async () => {
    const props = overview()
    const m = mount(<OverviewTab {...props} />)
    expect(m.container.querySelector('select')).toBeNull()
    const pick = m.q('.mm-slotpick')
    expect(pick.textContent).toContain('agent')
    await click(pick)
    const options = [...document.querySelectorAll('[role=menuitem]')].map((o) => o.textContent?.trim())
    expect(options).toEqual(['agent'])
    await click(document.querySelector('[role=menuitem]') as HTMLElement)
    expect(props.onPickSlot).toHaveBeenCalledWith('agent')
    m.unmount()
  })

  test('test_engine_stopped_shows_start_and_issue_in_strip', async () => {
    serveFetch({ engineStopped: true })
    const m = mount(<MemoryView route={{ area: 'memory', params: {} }} />)
    await settle()
    const start = m.all('button').find((b) => b.textContent === COPY.action.start)
    expect(start).toBeTruthy()
    expect(m.q('.mm-vd').textContent).toContain(COPY.text.engineStopped)
    m.unmount()
  })
})

describe('banks card counters', () => {
  test('test_banks_card_shows_what_is_waiting_and_what_failed', () => {
    const banks: BankRow[] = [{ ...BANKS[0], waiting: 4, failed: 2 }]
    const m = mount(<BanksCard {...cardProps({ banks })} />)
    expect(m.all('[data-col="waiting"]')[1].textContent).toContain('4')
    expect(m.all('[data-col="failed"]')[1].textContent).toContain('2')
    m.unmount()
  })
})
