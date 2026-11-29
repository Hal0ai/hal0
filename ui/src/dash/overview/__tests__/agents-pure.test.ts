// @vitest-environment happy-dom
// hermesRow / runRow / inProgress: the Agents panel's pure model.
import { afterEach, describe, expect, it } from 'vitest'
import { OV_HERMES, RUN } from './agents-fixtures'
import type { AgentOverview } from '@/api/hooks/useAgents'
import { hermesOutage, hermesRow, inProgress, piRow, runRow } from '../agents-pure'

afterEach(() => {
  delete (window as any).__hal0DeriveCardModel
})

describe('hermesRow', () => {
  it('reads served profiles, platforms and ctx from the primary slot', () => {
    const r = hermesRow(OV_HERMES, { active: 'Hermes' } as any, { metrics: { ctx: 263 }, ctx_effective: 66000 })
    expect(r.profiles).toEqual(['default', 'coder', 'hal0-brain', 'homelab', 'research'])
    expect(r.channels).toEqual(['telegram', 'webhook', 'api'])
    expect(r.ctx).toEqual({ used: 263, max: 66000, pct: 0 })
    expect(r.version).toBe('v0.22.4')
    expect(r.pyLine).toBe('py 3.14')
    expect(r.persona).toBe('Hermes')
    expect(r.approvals).toBe('smart')
  })

  it('is down when the unit is inactive and no card model is available', () =>
    expect(hermesRow({ ...OV_HERMES, units: { agent: 'inactive' } } as any, null, null).state).toBe('down'))

  it('is ready when the unit is active and no card model is available', () =>
    expect(hermesRow(OV_HERMES, null, null).state).toBe('ready'))

  it('is serving on the fallback when the slot is producing tokens', () =>
    expect(hermesRow(OV_HERMES, null, { metrics: { toks: 12 } }).state).toBe('serving'))

  it('is unknown without an overview or a record', () => expect(hermesRow(null, null, null).state).toBe('unknown'))

  it('falls back to the record liveness when the overview is absent', () => {
    expect(hermesRow(null, null, null, { name: 'hermes', status: 'installed', unit_active: true }).state).toBe('ready')
    expect(hermesRow(null, null, null, { name: 'hermes', status: 'installed', unit_active: false }).state).toBe('down')
  })

  it('takes the state from the card model when it is published', () => {
    ;(window as any).__hal0DeriveCardModel = () => ({ phase: 'serving' })
    expect(hermesRow({ ...OV_HERMES, units: { agent: 'inactive' } } as any, null, null).state).toBe('serving')
    ;(window as any).__hal0DeriveCardModel = () => ({ phase: 'broken' })
    expect(hermesRow(OV_HERMES, null, null).state).toBe('down')
    ;(window as any).__hal0DeriveCardModel = () => ({ phase: 'degraded', reasons: [{ reason: 'doctor_drift' }] })
    expect(hermesRow(OV_HERMES, null, null).state).toBe('ready')
  })

  describe('degraded card model (#3808)', () => {
    const withReasons = (...reasons: string[]) => {
      ;(window as any).__hal0DeriveCardModel = () => ({
        phase: 'degraded',
        reasons: reasons.map((reason) => ({ reason })),
      })
      return hermesRow(OV_HERMES, null, null).state
    }

    it.each(['gateway_down', 'api_unhealthy', 'provision_failed'])('reads down for the outage reason %s', (r) =>
      expect(withReasons(r)).toBe('down'))

    it.each(['provision_warn', 'doctor_drift', 'approvals_drift'])('keeps reading ready for the soft reason %s', (r) =>
      expect(withReasons(r)).toBe('ready'))

    it('lets an outage reason win in a mixed list', () => {
      expect(withReasons('doctor_drift', 'api_unhealthy', 'approvals_drift')).toBe('down')
      expect(withReasons('provision_warn', 'gateway_down')).toBe('down')
    })

    it('reads ready for an empty list, a missing list, or an unknown future reason', () => {
      expect(withReasons()).toBe('ready')
      ;(window as any).__hal0DeriveCardModel = () => ({ phase: 'degraded' })
      expect(hermesRow(OV_HERMES, null, null).state).toBe('ready')
      expect(withReasons('some_future_reason')).toBe('ready')
    })
  })

  it('treats a ctx counter of 0 as absent, not 0%', () => {
    const r = hermesRow(OV_HERMES, null, { metrics: { ctx: 0 }, ctx_effective: 66000 })
    expect(r.ctx).toBeNull()
  })

  it('names the persona by display name and has no ctx without a slot', () => {
    const r = hermesRow(
      OV_HERMES,
      { active: 'p1', personas: [{ id: 'p1', display_name: 'Pixel' }] } as any,
      null,
    )
    expect(r.persona).toBe('Pixel')
    expect(r.ctx).toBeNull()
  })

  it('lists a configured profile whose server is down apart from the served ones (#3157)', () => {
    const ov = {
      ...OV_HERMES,
      api_server: { healthy: true, profiles: ['default', 'coder'] },
      profiles: [
        { name: 'default', healthy: true },
        { name: 'coder', healthy: true },
        { name: 'ghost', healthy: false },
      ],
    } as any
    const r = hermesRow(ov, null, null)
    expect(r.profiles).toEqual(['default', 'coder'])
    expect(r.down).toEqual(['ghost'])
  })

  it('has nothing down when the gateway is down, or the server sends no profiles list', () => {
    const profiles = [{ name: 'default', healthy: false }, { name: 'ghost', healthy: false }]
    const gatewayDown = { ...OV_HERMES, api_server: { healthy: false, profiles: [] }, profiles } as any
    expect(hermesRow(gatewayDown, null, null).down).toEqual([])
    expect(hermesRow(OV_HERMES, null, null).down).toEqual([])
  })

  it('has empty lists when the overview carries none', () => {
    const r = hermesRow({ name: 'hermes', kind: 'daemon', installed: true } as any, null, null)
    expect(r.profiles).toEqual([])
    expect(r.down).toEqual([])
    expect(r.channels).toEqual([])
    expect(r.version).toBeNull()
    expect(r.pyLine).toBeNull()
  })
})

describe('piRow', () => {
  it('reads the installed version, adapter and a state word', () => {
    expect(
      piRow({ name: 'pi', installed: true, version: { installed: { pi: '0.9.1', adapter: '2' } } } as any),
    ).toEqual({ label: 'installed', version: 'v0.9.1', adapter: 'adapter 2' })
  })
  it('says not installed and unknown honestly', () => {
    expect(piRow({ name: 'pi', installed: false } as any).label).toBe('not installed')
    expect(piRow(null)).toEqual({ label: 'unknown', version: null, adapter: null })
  })
})

describe('runRow', () => {
  it('formats a running run with elapsed time', () =>
    expect(runRow({ ...RUN, status: 'running', created_at: 1000 }, 1252)).toMatchObject({
      key: 'r1',
      who: 'claude-code → hermes/coder',
      what: 'Fix the flaky test',
      time: 'running · 4m 12s',
      dot: 'serving',
    }))

  it('formats a finished run with relative time', () =>
    expect(runRow({ ...RUN, status: 'done' as any, updated_at: 1000 }, 1000 + 7200)).toMatchObject({
      time: 'done · 2 h ago',
      dot: '',
    }))

  it('treats completed like done', () =>
    expect(runRow({ ...RUN, status: 'completed', updated_at: 1000 }, 1030).time).toBe('done · just now'))

  it('formats a failed run', () =>
    expect(runRow({ ...RUN, status: 'failed', updated_at: 1000 }, 1000 + 600)).toMatchObject({
      time: 'failed · 10 min ago',
      dot: 'err',
    }))

  it('says waiting on approval when pending is set', () =>
    expect(runRow({ ...RUN, status: 'running', pending: { kind: 'approval' } }, 1100)).toMatchObject({
      time: 'waiting on approval',
      dot: 'ready',
    }))

  it('says waiting on input for a clarification wait even when pending is set', () =>
    expect(runRow({ ...RUN, status: 'waiting_for_clarification', pending: { q: 'which?' } }, 1100)).toMatchObject({
      time: 'waiting on input',
      dot: 'ready',
    }))

  it('formats a queued run', () =>
    expect(runRow({ ...RUN, status: 'queued' }, 1100)).toMatchObject({ time: 'queued', dot: 'ready' }))

  it('formats elapsed hours and seconds', () => {
    expect(runRow({ ...RUN, created_at: 1000 }, 1042).time).toBe('running · 42s')
    expect(runRow({ ...RUN, created_at: 1000 }, 1000 + 3725).time).toBe('running · 1h 2m')
  })

  it('has a dash for an empty input preview', () =>
    expect(runRow({ ...RUN, input_preview: '' }, 1100).what).toBe('—'))
})

describe('inProgress', () => {
  it('sums in_progress and running', () =>
    expect(inProgress({ by_status: { in_progress: 2, running: 1, done: 9 } })).toBe(3))
  it('is zero when neither key is present', () => expect(inProgress({ by_status: { done: 4 } })).toBe(0))
  it('is null when stats are unread', () => {
    expect(inProgress(undefined)).toBeNull()
    expect(inProgress({})).toBeNull()
  })
})

describe('hermesOutage (#4134)', () => {
  const ov = (over: Record<string, unknown>) => ({ ...OV_HERMES, ...over }) as AgentOverview
  const reason = (name: string, detail?: string) => ({ reason: name, detail, fix: 'none' as const })

  it('is null without an overview, and for a Hermes that serves', () => {
    expect(hermesOutage(null)).toBeNull()
    expect(hermesOutage(undefined)).toBeNull()
    expect(hermesOutage(ov({ phase: 'ready', degraded: [] }))).toBeNull()
  })

  it.each(['gateway_down', 'api_unhealthy', 'provision_failed'])('names the detail of %s', (name) =>
    expect(hermesOutage(ov({ phase: 'degraded', degraded: [reason(name, 'the detail')] }))).toBe('the detail'))

  it('joins several outages and falls back to the reason word when there is no detail', () =>
    expect(hermesOutage(ov({ phase: 'degraded', degraded: [reason('gateway_down', 'a'), reason('provision_failed')] }))).toBe('a; provision_failed'))

  it.each(['provision_warn', 'doctor_drift', 'approvals_drift', 'a_reason_added_later'])('%s is not an outage', (name) =>
    expect(hermesOutage(ov({ phase: 'degraded', degraded: [reason(name, 'x')] }))).toBeNull())

  it('reads the server phases down and broken', () => {
    expect(hermesOutage(ov({ phase: 'down', degraded: [] }))).toBe('the Hermes agent unit is not running')
    expect(hermesOutage(ov({ phase: 'broken', degraded: [] }))).toBe('the Hermes install is broken')
  })

  it.each(['working', 'not_installed', 'unknown', 'installed', 'serving'])('phase %s is not an outage', (phase) =>
    expect(hermesOutage(ov({ phase, degraded: [] }))).toBeNull())
})
