import { describe, expect, it, vi } from 'vitest'
import { readHealth } from '../../memory-area/area-pure'
import { healthReport, healthUnreachable, pathSteps } from '../../memory-area/area-test-fixtures'
import { healthVerdict } from '../../memory-area/health-pure'
import { allClearLine, clearState, memoryAttention, mergeAttention } from '../needs-you-pure'

describe('mergeAttention', () => {
  it('orders err, warn, accent and keeps both a notification and a diagnosis about one slot', () => {
    const out = mergeAttention({
      notifications: [
        { key: 'slot-error:code', kind: 'error', tone: 'warn', eyebrow: 'slot · error', body: 'code failed', actions: [] },
        { key: 'update', kind: 'update', tone: 'accent', eyebrow: 'update', body: '1.7.2', actions: [] },
      ],
      diagnoses: [
        { id: 'HAL0-SLOT-CODE-OOM', severity: 'fail', summary: 'code', detail: 'exit 137', fixable: true, next_steps: [] },
        { id: 'HAL0-API', severity: 'info', summary: 'api', detail: 'ok', fixable: false, next_steps: [] },
      ],
      failing: [],
      drift: null,
    })
    expect(out.map((i) => i.key)).toEqual(['doctor:HAL0-SLOT-CODE-OOM', 'slot-error:code', 'update'])
  })

  it('adds one drift item with a restart action', () => {
    const restart = vi.fn()
    const out = mergeAttention({
      notifications: [],
      diagnoses: [],
      failing: [],
      drift: { count: 2, slots: ['agent', 'brain'] },
      handlers: { restartDrift: restart },
    })
    expect(out[0]).toMatchObject({ key: 'drift', tone: 'warn' })
    expect(out[0].actions[0].label).toBe('restart drifted slots')
    out[0].actions[0].run()
    expect(restart).toHaveBeenCalledOnce()
  })

  it('explains slots whose configuration cannot render', () => {
    const [row] = mergeAttention({ notifications: [], diagnoses: [], failing: [], drift: { count: 1, slots: ['brain'], renderErrors: [{ slot: 'brain', error: 'invalid tune key' }] } })
    expect(row.body).toContain('brain: invalid tune key')
  })

  it('shows a disabled restarting… action while the drift restart is in flight', () => {
    const [d] = mergeAttention({
      notifications: [], diagnoses: [], failing: [],
      drift: { count: 1, slots: ['agent'] },
      handlers: { driftPending: true },
    })
    expect(d.actions).toHaveLength(1)
    expect(d.actions[0]).toMatchObject({ label: 'restarting…', disabled: true })
  })

  it('keeps the drift wording from the old banner', () => {
    const [d] = mergeAttention({ notifications: [], diagnoses: [], failing: [], drift: { count: 1, slots: ['agent'] } })
    expect(d.eyebrow).toBe('update · slots need restart')
    expect(d.body).toContain('1 slot needs restart')
    expect(d.body).toContain('agent')
  })

  it('does not double-list drift when the notification source carries its own drift row', () => {
    const out = mergeAttention({
      notifications: [{ key: 'update:drift', kind: 'drift', tone: 'warn', eyebrow: 'update · slot drift', body: 'x', actions: [] }],
      diagnoses: [],
      failing: [],
      drift: { count: 1, slots: ['agent'] },
    })
    expect(out.map((i) => i.key)).toEqual(['drift'])
  })

  it('maps critical and fail to err, warn to warn, and drops info', () => {
    const d = (id: string, severity: any) => ({ id, severity, summary: id, detail: '', fixable: false, next_steps: [] })
    const out = mergeAttention({
      notifications: [],
      diagnoses: [d('A', 'warn'), d('B', 'critical'), d('C', 'info'), d('D', 'fail')],
      failing: [],
      drift: null,
    })
    expect(out.map((i) => [i.key, i.tone])).toEqual([
      ['doctor:B', 'err'],
      ['doctor:D', 'err'],
      ['doctor:A', 'warn'],
    ])
  })

  it('turns failing health checks into err items keyed by check name', () => {
    const out = mergeAttention({ notifications: [], diagnoses: [], failing: ['slot_manager: errored: code', 'disk_state'], drift: null })
    expect(out.map((i) => [i.key, i.tone])).toEqual([
      ['health:slot_manager', 'err'],
      ['health:disk_state', 'err'],
    ])
    expect(out[0].body).toBe('slot_manager: errored: code')
  })

  it('offers a run action only for command steps that map to a typed action', () => {
    const run = vi.fn()
    const mapped = { kind: 'command' as const, label: 'restart slot code', target: 'hal0 slot restart code' }
    const unmapped = { kind: 'command' as const, label: 'weird', target: 'rm -rf /' }
    const manual = { kind: 'manual' as const, label: 'check cable', target: '' }
    const [item] = mergeAttention({
      notifications: [],
      diagnoses: [{ id: 'X', severity: 'fail', summary: 's', detail: 'd', fixable: true, next_steps: [mapped, unmapped, manual] }],
      failing: [],
      drift: null,
      handlers: { runStep: run },
    })
    expect(item.actions.map((a) => a.label)).toEqual(['restart slot code'])
    item.actions[0].run()
    expect(run).toHaveBeenCalledWith(mapped)
  })

  it('falls back to an open-doctor action when nothing is runnable', () => {
    const open = vi.fn()
    const [item] = mergeAttention({
      notifications: [],
      diagnoses: [{ id: 'X', severity: 'warn', summary: 's', detail: 'd', fixable: false, next_steps: [] }],
      failing: [],
      drift: null,
      handlers: { openDoctor: open },
    })
    expect(item.actions.map((a) => a.label)).toEqual(['open doctor'])
    item.actions[0].run()
    expect(open).toHaveBeenCalledOnce()
  })

  it('maps notification actions onto run and keeps the primary flag', () => {
    const go = vi.fn()
    const [item] = mergeAttention({
      notifications: [
        { key: 'approval:1', kind: 'approval', tone: 'accent', eyebrow: 'approval', body: 'b', actions: [{ label: 'Approve', onClick: go, primary: true }, { label: 'Deny', onClick: vi.fn() }] },
      ],
      diagnoses: [],
      failing: [],
      drift: null,
    })
    expect(item.actions.map((a) => [a.label, !!a.primary])).toEqual([['Approve', true], ['Deny', false]])
    item.actions[0].run()
    expect(go).toHaveBeenCalledOnce()
  })
})

describe('allClearLine', () => {
  const base = { doctorKnown: true, slotsHealthy: [13, 13] as [number, number], diskFreeMb: 124429, channel: 'nightly', available: null, checkedAt: new Date(2026, 9, 29, 15, 10) }
  it('composes the line', () =>
    expect(allClearLine(base)).toBe('All clear · doctor ok · 13/13 slots healthy · disk 121 GB free · up to date on nightly · checked 15:10'))
  it('renders an em dash for an unsourced disk figure and drops an unknown channel', () =>
    expect(allClearLine({ ...base, diskFreeMb: null, channel: null })).toBe('All clear · doctor ok · 13/13 slots healthy · disk — free · checked 15:10'))
  it('says doctor unavailable instead of doctor ok when the doctor feed has not answered', () => {
    const line = allClearLine({ ...base, doctorKnown: false })
    expect(line).toContain('doctor unavailable')
    expect(line).not.toContain('doctor ok')
  })
  it('does not say All clear before the feeds have answered (#4124)', () => {
    const line = allClearLine({ ...base, state: 'checking', doctorKnown: false, slotsHealthy: [0, 0], diskFreeMb: null })
    expect(line.startsWith('Checking…')).toBe(true)
    expect(line).not.toContain('All clear')
    // Not in yet is not the same as unavailable.
    expect(line).toContain('doctor pending')
    expect(line).not.toContain('doctor unavailable')
    expect(line).not.toContain('0/0')
  })
  it('says Status unknown when the health feed failed', () => {
    const line = allClearLine({ ...base, state: 'unknown', doctorKnown: false })
    expect(line.startsWith('Status unknown')).toBe(true)
    expect(line).not.toContain('All clear')
    expect(line).toContain('doctor unavailable')
  })
  it('known is the default and reads as before', () =>
    expect(allClearLine({ ...base, state: 'known' })).toBe(allClearLine(base)))
  it('omits the slot segment when no slot list is known', () =>
    expect(allClearLine({ ...base, slotsHealthy: [0, 0] })).not.toContain('slots healthy'))
  it('zero-pads the clock', () =>
    expect(allClearLine({ ...base, checkedAt: new Date(2026, 9, 29, 7, 5) })).toContain('checked 07:05'))
})

describe('the agent and memory sources (#4134)', () => {
  const none = { notifications: [], diagnoses: [], failing: [], drift: null }

  it('adds one err row for down profiles, and none for an empty list', () => {
    const open = vi.fn()
    const [row] = mergeAttention({ ...none, profilesDown: ['coder'], handlers: { openAgents: open } })
    expect(row).toMatchObject({ key: 'agents:hermes:profiles', tone: 'err', body: 'Profile coder is not answering.' })
    row.actions[0].run()
    expect(open).toHaveBeenCalledOnce()
    expect(mergeAttention({ ...none, profilesDown: [] })).toEqual([])
    expect(mergeAttention(none)).toEqual([])
  })

  it('adds the memory row with its own tone and sorts it by tone', () => {
    const out = mergeAttention({
      ...none,
      failing: ['disk_state: low'],
      memory: { tone: 'warn', body: '1 thing needs you. It is step 4, knowledge: x.' },
      drift: { count: 1, slots: ['a'] },
    })
    expect(out.map((i) => i.key)).toEqual(['health:disk_state', 'memory:health', 'drift'])
    expect(mergeAttention({ ...none, memory: null })).toEqual([])
  })
})

describe('memoryAttention', () => {
  const view = (data: unknown, isError = false) => readHealth({ data: data as never, isError })

  it('is the Memory page verdict, word for word', () => {
    const report = healthReport({ steps: pathSteps({ knowledge: { reason: 'knowledge_stale', figures: { pages_stale: 14, models_stale: 0, refresh_failed: 0 } } }) })
    const verdict = healthVerdict(report)
    expect(verdict.kind).toBe('attention')
    expect(memoryAttention(view(report))).toEqual({ tone: 'warn', body: `${verdict.lead}. ${verdict.detail}` })
  })

  it('is null when every step is clear', () => expect(memoryAttention(view(healthReport()))).toBeNull())

  it('is an err row when the engine is unreachable', () =>
    expect(memoryAttention(view(healthUnreachable()))).toEqual({ tone: 'err', body: 'The memory engine is not answering.' }))

  it('is null for off, another engine, loading and a failed read', () => {
    expect(memoryAttention({ kind: 'off' })).toBeNull()
    expect(memoryAttention({ kind: 'unsupported' })).toBeNull()
    expect(memoryAttention(view(undefined))).toBeNull()
    expect(memoryAttention(view(undefined, true))).toBeNull()
  })
})

describe('clearState', () => {
  const src = (name: string, loading = false, failed = false) => ({ name, loading, failed })

  it('is known only when every source answered', () =>
    expect(clearState([src('a'), src('b')])).toEqual({ state: 'known', unread: [] }))
  it('is checking while any source loads', () =>
    expect(clearState([src('a'), src('b', true)])).toEqual({ state: 'checking', unread: [] }))
  it('is unknown, naming each failed source, even while another still loads', () =>
    expect(clearState([src('a', false, true), src('b', true), src('c', false, true)])).toEqual({ state: 'unknown', unread: ['a', 'c'] }))
  it('with no sources there is nothing to wait for', () =>
    expect(clearState([])).toEqual({ state: 'known', unread: [] }))
})

describe('allClearLine with unread sources', () => {
  const base = { doctorKnown: true, slotsHealthy: [0, 0] as [number, number], diskFreeMb: null, channel: null, available: null, checkedAt: new Date(2026, 9, 29, 15, 10) }
  it('names them straight after the lead', () =>
    expect(allClearLine({ ...base, state: 'unknown', unread: ['slot list', 'memory'] })).toBe(
      'Status unknown · could not read slot list, memory · doctor ok · disk — free · checked 15:10',
    ))
  it('an empty list adds nothing', () =>
    expect(allClearLine({ ...base, unread: [] })).toBe('All clear · doctor ok · disk — free · checked 15:10'))
})
