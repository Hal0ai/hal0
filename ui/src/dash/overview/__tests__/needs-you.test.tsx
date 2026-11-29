// @vitest-environment happy-dom
//
// OvNeedsYou: the merged attention inbox. The real merge runs; only the data hooks are mocked.
import React from 'react'
import { createRoot } from 'react-dom/client'
import { act } from 'react-dom/test-utils'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { healthReport, healthUnreachable, pathSteps } from '../../memory-area/area-test-fixtures'

;(globalThis as any).IS_REACT_ACT_ENVIRONMENT = true
;(globalThis as any).React = React

const HEALTH_OK = { data: { status: 'ok', checks: { disk_state: { ok: true, free_mb: 124429 } } } }
const SLOTS_OK = { data: [{ name: 'a', state: 'ready' }, { name: 'b', state: 'offline' }] }

// Hermes answering with one healthy configured profile, and memory with every step clear.
const HERMES_OK = { data: { api_server: { healthy: true, profiles: ['default'] }, profiles: [{ name: 'default', healthy: true }] } }
const hermesWith = (profiles: Array<{ name: string; healthy: boolean }>) => ({
  data: { api_server: { healthy: true, profiles: ['default'] }, profiles: [{ name: 'default', healthy: true }, ...profiles] },
})
const MEMORY_OK = { data: healthReport() }

const state: { notifs: any[]; diagnoses: any[]; doctor: any; restartPending: boolean; failing: string[]; drift: any; driftQ: any; updates: any; health: any; slots: any; hermes: any; memoryOn: boolean; memoryGate: any; memory: any; memoryAsked: boolean[] } = {
  hermes: HERMES_OK,
  memoryOn: true,
  memoryGate: {},
  driftQ: {},
  memory: MEMORY_OK,
  memoryAsked: [],
  notifs: [],
  diagnoses: [],
  doctor: {},
  restartPending: false,
  failing: [],
  drift: { count: 0, slots: [] },
  updates: { hal0: { current: '1.7.1', available: null, channel: 'nightly' } },
  health: HEALTH_OK,
  slots: SLOTS_OK,
}
const run = vi.fn()
const restart = vi.fn()

vi.mock('../../notifications.jsx', () => ({ useNotifications: () => ({ actionableItems: state.notifs }) }))
vi.mock('@/api/hooks/useDiagnoses', () => ({ useDiagnoses: () => ({ diagnoses: state.diagnoses, verdict: 'ok', isLoading: false, isError: false, doctorFeedPending: false, ...state.doctor }) }))
vi.mock('../../diagnostics/useNextStepRunner.js', () => ({ useNextStepRunner: () => ({ run }) }))
vi.mock('@/api/hooks/useRuntime', () => ({
  useHealthSystem: () => state.health,
  failingChecks: () => state.failing,
}))
vi.mock('@/api/hooks/useUpdates', () => ({
  useSlotDrift: () => ({ data: state.drift, ...state.driftQ }),
  useRestartDriftedSlots: () => ({ mutate: restart, isPending: state.restartPending }),
  useUpdateState: () => ({ data: state.updates }),
}))
vi.mock('@/api/hooks/useSlots', () => ({
  useSlots: () => state.slots,
}))
vi.mock('@/api/hooks/useAgents', () => ({
  useAgentOverview: (name: string) => (name === 'hermes' ? state.hermes : { data: null }),
}))
vi.mock('@/api/hooks/useMemory', () => ({
  useMemoryEnabledState: () => ({ enabled: state.memoryOn, pending: false, failed: false, ...state.memoryGate }),
  useMemoryHealth: (opts: { enabled?: boolean } = {}) => {
    state.memoryAsked.push(opts.enabled !== false)
    return opts.enabled === false ? { data: undefined, isLoading: false, isError: false } : state.memory
  },
}))

await import('../shell.jsx')
await import('../needs-you.jsx')
const OvNeedsYou = (window as any).OvNeedsYou as React.ComponentType<{ onGo: (id: string) => void }>

let host: HTMLDivElement
let root: ReturnType<typeof createRoot>

function mount(onGo: (id: string) => void = () => {}) {
  host = document.createElement('div')
  document.body.appendChild(host)
  root = createRoot(host)
  act(() => {
    root.render(<OvNeedsYou onGo={onGo} />)
  })
}
const button = (label: string) =>
  [...host.querySelectorAll('button')].find((b) => b.textContent === label) as HTMLButtonElement | undefined

beforeEach(() => {
  state.notifs = []
  state.diagnoses = []
  state.doctor = {}
  state.restartPending = false
  state.failing = []
  state.drift = { count: 0, slots: [] }
  state.health = HEALTH_OK
  state.slots = SLOTS_OK
  state.hermes = HERMES_OK
  state.memoryOn = true
  state.memoryGate = {}
  state.driftQ = {}
  state.memory = MEMORY_OK
  state.memoryAsked = []
  run.mockClear()
  restart.mockClear()
})
afterEach(() => {
  act(() => root.unmount())
  host.remove()
})

describe('OvNeedsYou', () => {
  it('shows the all-clear line and a Run doctor link when nothing needs attention', () => {
    const onGo = vi.fn()
    mount(onGo)
    expect(host.querySelector('.ov-inbox-clear')).not.toBeNull()
    expect(host.querySelector('.ov-inbox.has')).toBeNull()
    expect(host.textContent).toContain('All clear')
    expect(host.textContent).toContain('2/2 slots healthy')
    expect(host.textContent).toContain('disk 121 GB free')
    expect(host.textContent).toContain('up to date on nightly')
    act(() => button('Run doctor →')!.click())
    expect(onGo).toHaveBeenCalledWith('settings/doctor')
  })

  it('renders an approval as an accent row and fires the clicked action', () => {
    const approve = vi.fn()
    const deny = vi.fn()
    state.notifs = [
      {
        key: 'approval:1', kind: 'approval', tone: 'accent', eyebrow: 'approval · tool call', body: 'allow shell?',
        actions: [{ label: 'Approve', onClick: approve, primary: true }, { label: 'Deny', onClick: deny }],
      },
    ]
    mount()
    expect(host.querySelector('.ov-inbox.has')).not.toBeNull()
    const row = host.querySelector('.ov-att.accent')!
    expect(row.querySelector('.ov-eye')!.textContent).toBe('approval · tool call')
    expect(button('Approve')!.className).toContain('primary')
    expect(button('Deny')!.className).not.toContain('primary')
    act(() => button('Approve')!.click())
    expect(approve).toHaveBeenCalledOnce()
    expect(deny).not.toHaveBeenCalled()
  })

  it('runs a command next step through the runner', () => {
    const step = { kind: 'command', label: 'restart slot code', target: 'hal0 slot restart code' }
    state.diagnoses = [{ id: 'HAL0-SLOT-CODE-OOM', severity: 'fail', confidence: 'high', summary: 'code OOM', detail: 'exit 137', evidence: [], fixable: true, next_steps: [step] }]
    mount()
    expect(host.querySelector('.ov-att.err')).not.toBeNull()
    act(() => button('restart slot code')!.click())
    expect(run).toHaveBeenCalledWith(step)
  })

  it('restarts drifted slots from the drift row', () => {
    state.drift = { count: 2, slots: [{ slot: 'agent', diffs: [] }, { slot: 'brain', diffs: [] }] }
    mount()
    expect(host.querySelector('.ov-att.warn')!.textContent).toContain('agent, brain')
    act(() => button('restart drifted slots')!.click())
    expect(restart).toHaveBeenCalledWith(undefined)
  })

  it('counts items in the header note and routes open doctor to settings/doctor', () => {
    const onGo = vi.fn()
    state.failing = ['slot_manager: errored: code']
    mount(onGo)
    expect(host.textContent).toContain('1 item')
    act(() => button('open doctor')!.click())
    expect(onGo).toHaveBeenCalledWith('settings/doctor')
  })

  it('does not say All clear while the health feed is still loading (#4124)', () => {
    state.health = { data: undefined, isLoading: true }
    state.slots = { data: undefined, isLoading: true }
    mount()
    const line = host.querySelector('[data-testid="ov-inbox-clear"]')!
    expect(line.getAttribute('data-state')).toBe('checking')
    expect(line.textContent).toContain('Checking…')
    expect(line.textContent).not.toContain('All clear')
    expect(line.textContent).not.toContain('0/0')
  })

  it('says Status unknown when the health feed failed with nothing to show', () => {
    state.health = { data: undefined, isLoading: false, isError: true }
    mount()
    const line = host.querySelector('[data-testid="ov-inbox-clear"]')!
    expect(line.getAttribute('data-state')).toBe('unknown')
    expect(line.textContent).toContain('Status unknown')
    expect(line.textContent).not.toContain('All clear')
  })

  it('keeps All clear when a refresh fails but the last answer is still held', () => {
    state.health = { ...HEALTH_OK, isLoading: false, isError: true }
    mount()
    expect(host.querySelector('[data-testid="ov-inbox-clear"]')!.getAttribute('data-state')).toBe('known')
    expect(host.textContent).toContain('All clear')
  })

  it('Status unknown does not stick: the next good answer reads All clear', () => {
    state.health = { data: undefined, isLoading: false, isError: true }
    mount()
    expect(host.querySelector('[data-testid="ov-inbox-clear"]')!.getAttribute('data-state')).toBe('unknown')
    // The health feed recovers; the hook now returns data and no error.
    state.health = HEALTH_OK
    act(() => {
      root.render(<OvNeedsYou onGo={() => {}} />)
    })
    const line = host.querySelector('[data-testid="ov-inbox-clear"]')!
    expect(line.getAttribute('data-state')).toBe('known')
    expect(line.textContent).toContain('All clear')
    expect(line.textContent).not.toContain('Status unknown')
  })

  it('a box with no slots settles to All clear, without a slot count, and never stays Checking', () => {
    state.slots = { data: [], isLoading: false }
    mount()
    const line = host.querySelector('[data-testid="ov-inbox-clear"]')!
    expect(line.getAttribute('data-state')).toBe('known')
    expect(line.textContent).toContain('All clear')
    expect(line.textContent).not.toContain('Checking')
    expect(line.textContent).not.toContain('slots healthy')
  })

  it('a slot list that failed to load reads Status unknown and names the slot list (#4134)', () => {
    state.slots = { data: undefined, isLoading: false, isError: true }
    mount()
    const line = host.querySelector('[data-testid="ov-inbox-clear"]')!
    expect(line.getAttribute('data-state')).toBe('unknown')
    expect(line.textContent).toContain('Status unknown')
    expect(line.textContent).toContain('could not read slot list')
    expect(line.textContent).not.toContain('All clear')
    expect(line.textContent).not.toContain('Checking')
  })

  it('a slot list whose refresh failed but is still held keeps All clear', () => {
    state.slots = { ...SLOTS_OK, isLoading: false, isError: true }
    mount()
    expect(host.querySelector('[data-testid="ov-inbox-clear"]')!.getAttribute('data-state')).toBe('known')
  })

  describe('agent profiles (#4134)', () => {
    it('lists a profile that is down, in red, and opens the Agents page', () => {
      const onGo = vi.fn()
      state.hermes = hermesWith([{ name: 'coder', healthy: false }])
      mount(onGo)
      expect(host.querySelector('[data-testid="ov-inbox-clear"]')).toBeNull()
      const row = host.querySelector('.ov-att.err')!
      expect(row.querySelector('.ov-eye')!.textContent).toBe('agents · hermes')
      expect(row.querySelector('.ov-body')!.textContent).toBe('Profile coder is not answering.')
      act(() => button('open agents')!.click())
      expect(onGo).toHaveBeenCalledWith('agent')
    })

    it('names every profile that is down in one row', () => {
      state.hermes = hermesWith([{ name: 'coder', healthy: false }, { name: 'writer', healthy: false }, { name: 'ok', healthy: true }])
      mount()
      expect(host.querySelectorAll('.ov-att').length).toBe(1)
      expect(host.querySelector('.ov-body')!.textContent).toBe('2 profiles are not answering: coder, writer.')
    })

    it('does not count a directory whose name starts with a dot', () => {
      state.hermes = hermesWith([{ name: '.coder-removed', healthy: false }])
      mount()
      expect(host.querySelector('[data-testid="ov-inbox-clear"]')!.getAttribute('data-state')).toBe('known')
    })

    it('says in red that Hermes is not serving when its gateway is down, in the route\'s words', () => {
      const onGo = vi.fn()
      state.hermes = {
        data: {
          phase: 'degraded',
          api_server: { healthy: false, profiles: [] },
          profiles: [{ name: 'default', healthy: false }, { name: 'coder', healthy: false }],
          degraded: [
            { reason: 'gateway_down', detail: 'hermes-gateway.service is failed', fix: 'restart_gateway' },
            { reason: 'doctor_drift', detail: 'ownership: wrong owner', fix: 'cli' },
          ],
        },
      }
      mount(onGo)
      // One row: with the gateway down no profile is named, and a soft reason is not an outage.
      expect(host.querySelectorAll('.ov-att').length).toBe(1)
      const row = host.querySelector('.ov-att.err')!
      expect(row.querySelector('.ov-eye')!.textContent).toBe('agents · hermes')
      expect(row.querySelector('.ov-body')!.textContent).toBe('Hermes is not serving: hermes-gateway.service is failed.')
      act(() => button('open agents')!.click())
      expect(onGo).toHaveBeenCalledWith('agent')
    })

    it('a degraded Hermes with only soft reasons leaves the banner clear', () => {
      state.hermes = { data: { ...HERMES_OK.data, phase: 'degraded', degraded: [{ reason: 'approvals_drift', detail: 'x', fix: 'resync_approvals' }] } }
      mount()
      expect(host.querySelector('[data-testid="ov-inbox-clear"]')!.getAttribute('data-state')).toBe('known')
    })

    it('stays clear on a box with no Hermes overview', () => {
      state.hermes = { data: null, isLoading: false, isError: false }
      mount()
      expect(host.querySelector('[data-testid="ov-inbox-clear"]')!.getAttribute('data-state')).toBe('known')
    })

    it('reads Checking while the overview loads and Status unknown when it cannot be read', () => {
      state.hermes = { data: undefined, isLoading: true }
      mount()
      expect(host.querySelector('[data-testid="ov-inbox-clear"]')!.getAttribute('data-state')).toBe('checking')
      state.hermes = { data: undefined, isLoading: false, isError: true }
      act(() => {
        root.render(<OvNeedsYou onGo={() => {}} />)
      })
      const line = host.querySelector('[data-testid="ov-inbox-clear"]')!
      expect(line.getAttribute('data-state')).toBe('unknown')
      expect(line.textContent).toContain('could not read agents')
    })
  })

  describe('memory (#4134)', () => {
    const failing = () =>
      healthReport({ steps: pathSteps({ knowledge: { reason: 'knowledge_refresh_failed', figures: { pages_stale: 14, models_stale: 0, refresh_failed: 1 } } }) })

    it('carries the Memory page verdict as a row and opens Memory, Health', () => {
      const onGo = vi.fn()
      state.memory = { data: failing() }
      mount(onGo)
      expect(host.querySelector('[data-testid="ov-inbox-clear"]')).toBeNull()
      const row = host.querySelector('.ov-att.warn')!
      expect(row.querySelector('.ov-eye')!.textContent).toBe('memory')
      expect(row.querySelector('.ov-body')!.textContent).toMatch(/^1 thing needs you\. It is step \d, knowledge: /)
      act(() => button('open memory health')!.click())
      expect(onGo).toHaveBeenCalledWith('memory/health')
    })

    it('says in red that the engine is not answering', () => {
      state.memory = { data: healthUnreachable() }
      mount()
      expect(host.querySelector('.ov-att.err .ov-body')!.textContent).toBe('The memory engine is not answering.')
    })

    it('reads Checking while memory health loads and Status unknown when it cannot be read', () => {
      state.memory = { data: undefined, isLoading: true, isError: false }
      mount()
      expect(host.querySelector('[data-testid="ov-inbox-clear"]')!.getAttribute('data-state')).toBe('checking')
      state.memory = { data: undefined, isLoading: false, isError: true }
      act(() => {
        root.render(<OvNeedsYou onGo={() => {}} />)
      })
      const line = host.querySelector('[data-testid="ov-inbox-clear"]')!
      expect(line.getAttribute('data-state')).toBe('unknown')
      expect(line.textContent).toContain('could not read memory')
    })

    it('with memory switched off: does not ask for memory health and can say All clear', () => {
      state.memoryOn = false
      state.memory = { data: failing() }
      mount()
      expect(state.memoryAsked.length).toBeGreaterThan(0)
      expect(state.memoryAsked.every((asked) => asked === false)).toBe(true)
      expect(host.querySelector('[data-testid="ov-inbox-clear"]')!.getAttribute('data-state')).toBe('known')
    })

    it('an answer that says memory is off gives no row and no unknown', () => {
      state.memory = { data: { enabled: false, reason: 'memory_disabled', checked_at: '', verdict: null, partial: [], steps: [] } }
      mount()
      expect(host.querySelector('[data-testid="ov-inbox-clear"]')!.getAttribute('data-state')).toBe('known')
    })
  })

  describe('slot drift (#4134 review)', () => {
    it('reads Checking while the drift read loads', () => {
      state.drift = undefined
      state.driftQ = { isLoading: true }
      mount()
      expect(host.querySelector('[data-testid="ov-inbox-clear"]')!.getAttribute('data-state')).toBe('checking')
    })

    it('reads Status unknown and names slot drift when the drift read failed with nothing held', () => {
      state.drift = undefined
      state.driftQ = { isLoading: false, isError: true }
      mount()
      const line = host.querySelector('[data-testid="ov-inbox-clear"]')!
      expect(line.getAttribute('data-state')).toBe('unknown')
      expect(line.textContent).toContain('could not read slot drift')
    })

    it('a drift refresh that failed while the last answer is held keeps All clear', () => {
      state.driftQ = { isLoading: false, isError: true }
      mount()
      expect(host.querySelector('[data-testid="ov-inbox-clear"]')!.getAttribute('data-state')).toBe('known')
    })
  })

  describe('the memory gate (#4134 review)', () => {
    it('reads Checking, not All clear, while /api/status has not answered', () => {
      state.memoryOn = false
      state.memoryGate = { pending: true }
      mount()
      const line = host.querySelector('[data-testid="ov-inbox-clear"]')!
      expect(line.getAttribute('data-state')).toBe('checking')
      expect(line.textContent).not.toContain('All clear')
      // Memory health is not asked for until the gate says memory is on.
      expect(state.memoryAsked.every((asked) => asked === false)).toBe(true)
    })

    it('reads Status unknown and names memory when /api/status failed with nothing held', () => {
      state.memoryOn = false
      state.memoryGate = { failed: true }
      mount()
      const line = host.querySelector('[data-testid="ov-inbox-clear"]')!
      expect(line.getAttribute('data-state')).toBe('unknown')
      expect(line.textContent).toContain('could not read memory')
      expect(line.textContent).not.toContain('All clear')
    })

    it('moves from Checking to the memory row once the gate answers on', () => {
      state.memoryOn = false
      state.memoryGate = { pending: true }
      state.memory = { data: healthReport({ steps: pathSteps({ knowledge: { reason: 'knowledge_stale', figures: { pages_stale: 3, models_stale: 0, refresh_failed: 0 } } }) }) }
      mount()
      expect(host.querySelector('[data-testid="ov-inbox-clear"]')!.getAttribute('data-state')).toBe('checking')
      state.memoryOn = true
      state.memoryGate = {}
      act(() => {
        root.render(<OvNeedsYou onGo={() => {}} />)
      })
      expect(host.querySelector('[data-testid="ov-inbox-clear"]')).toBeNull()
      expect(host.querySelector('.ov-att .ov-eye')!.textContent).toBe('memory')
    })
  })

  it('names every source that could not be read', () => {
    state.slots = { data: undefined, isLoading: false, isError: true }
    state.memory = { data: undefined, isLoading: false, isError: true }
    mount()
    expect(host.querySelector('[data-testid="ov-inbox-clear"]')!.textContent).toContain('could not read slot list, memory')
  })

  it('does not claim doctor ok while the doctor feed is loading', () => {
    state.doctor = { isLoading: true }
    mount()
    expect(host.textContent).toContain('doctor unavailable')
    expect(host.textContent).not.toContain('doctor ok')
  })

  it('says doctor ok when the feed answered', () => {
    mount()
    expect(host.textContent).toContain('doctor ok')
  })

  it('disables the drift action and shows restarting… while the restart runs', () => {
    state.drift = { count: 1, slots: [{ slot: 'agent', diffs: [] }] }
    state.restartPending = true
    mount()
    expect(button('restart drifted slots')).toBeUndefined()
    const b = button('restarting…')!
    expect(b.disabled).toBe(true)
    act(() => b.click())
    expect(restart).not.toHaveBeenCalled()
  })
})
