// hal0 Overview v2 — Needs you: one inbox for notifications, doctor diagnoses, failing health
// checks, a Hermes outage, agent profiles that are down, the memory verdict and post-update slot
// drift. Replaces
// the old "Needs attention" card and SlotDriftBanner.
// Window-global module (OvNeedsYou); the merge rules live in needs-you-pure.ts.

import { useNotifications } from '../notifications.jsx'
import { useDiagnoses } from '@/api/hooks/useDiagnoses'
import { useNextStepRunner } from '../diagnostics/useNextStepRunner.js'
import { useHealthSystem, failingChecks } from '@/api/hooks/useRuntime'
import { useSlotDrift, useRestartDriftedSlots, useUpdateState } from '@/api/hooks/useUpdates'
import { useSlots } from '@/api/hooks/useSlots'
import { useAgentOverview } from '@/api/hooks/useAgents'
import { useMemoryEnabledState, useMemoryHealth } from '@/api/hooks/useMemory'
import { downProfiles } from '../agents/agent-phase'
import { readHealth } from '../memory-area/area-pure'
import { slotIndicatorFromPhase } from '../slot-status.js'
import { hermesOutage } from './agents-pure'
import { mergeAttention, allClearLine, clearState, memoryAttention } from './needs-you-pure'

const { useMemo } = React

function InboxRow({ item }) {
  return (
    <div className={'ov-att ' + item.tone}>
      <span className="ov-bar" />
      <div>
        <div className="ov-eye">{item.eyebrow}</div>
        <div className="ov-body">{item.body}</div>
      </div>
      <div className="ov-acts">
        {item.actions.map((a) => (
          <button
            key={a.label}
            className={'btn sm' + (a.primary ? ' primary' : '') + (a.danger ? ' danger' : '')}
            disabled={a.disabled}
            onClick={a.run}
          >
            {a.label}
          </button>
        ))}
      </div>
    </div>
  )
}

export function OvNeedsYou({ onGo }) {
  const go = onGo || ((id) => { window.location.hash = '#' + id })
  const notifications = useNotifications().actionableItems
  const { diagnoses, isLoading, isError, doctorFeedPending } = useDiagnoses()
  const { run } = useNextStepRunner()
  const health = useHealthSystem()
  const driftQ = useSlotDrift()
  const restart = useRestartDriftedSlots()
  const updates = useUpdateState()
  const slotsQ = useSlots()
  // The same two reads the Agents card and the Memory page make, under the same query keys.
  const hermesQ = useAgentOverview('hermes')
  // Whether memory is on is itself a read: until /api/status answers, memory has not answered.
  const gate = useMemoryEnabledState()
  const memoryOn = gate.enabled
  const memoryQ = useMemoryHealth({ enabled: memoryOn })
  const memoryView = gate.pending
    ? { kind: 'loading' }
    : gate.failed
      ? { kind: 'failed' }
      : memoryOn
        ? readHealth({ data: memoryQ.data, isError: memoryQ.isError })
        : { kind: 'off' }

  const failing = failingChecks(health.data)
  const driftCount = driftQ.data?.count ?? 0
  const drift = driftCount > 0
    ? { count: driftCount, slots: (driftQ.data?.slots ?? []).map((s) => s.slot).filter(Boolean), renderErrors: (driftQ.data?.slots ?? []).filter((s) => s.render_error).map((s) => ({ slot: s.slot, error: s.render_error })) }
    : null

  const openDoctor = () => go('settings/doctor')
  const items = mergeAttention({
    notifications,
    diagnoses,
    failing,
    drift,
    hermesOutage: hermesOutage(hermesQ.data),
    profilesDown: downProfiles(hermesQ.data),
    memory: memoryAttention(memoryView),
    handlers: {
      runStep: run,
      restartDrift: () => restart.mutate(undefined),
      driftPending: restart.isPending,
      openDoctor,
      openAgents: () => go('agent'),
      openMemoryHealth: () => go('memory/health'),
    },
  })

  // The clock only moves when a source refreshes, not on every render.
  const checkedAt = useMemo(() => new Date(), [diagnoses, health.data, driftQ.data, hermesQ.data, memoryQ.data])

  const doctorLink = <button className="ov-lnk" onClick={openDoctor}>Run doctor →</button>

  if (items.length === 0) {
    const slots = slotsQ.data ?? []
    const healthy = slots.filter((s) => slotIndicatorFromPhase(s).cls !== 'error').length
    const hal0 = updates.data?.hal0
    // #4124, #4134: an empty list is "All clear" only once every source the list is merged from
    // has answered. Before that nothing was measured; after a failure part of it could not be.
    // A source that failed but still holds an earlier answer is read from that answer.
    const source = (name, q) => ({ name, loading: !!q.isLoading, failed: !!q.isError && q.data == null })
    const { state, unread } = clearState([
      source('health checks', health),
      source('slot list', slotsQ),
      source('slot drift', driftQ),
      source('agents', hermesQ),
      { name: 'memory', loading: memoryView.kind === 'loading', failed: memoryView.kind === 'failed' },
    ])
    const line = allClearLine({
      state,
      unread,
      doctorKnown: !isLoading && !isError && !doctorFeedPending,
      slotsHealthy: [healthy, slots.length],
      diskFreeMb: health.data?.checks?.disk_state?.free_mb ?? null,
      channel: hal0?.channel ?? null,
      available: hal0?.available && hal0.available !== hal0.current ? hal0.available : null,
      checkedAt,
    })
    const parts = line.split(' · ')
    return (
      <section className="ov-card ov-inbox">
        <div className="ov-inbox-clear" data-state={state} data-testid="ov-inbox-clear">
          <b>{parts[0]}</b>
          <span>{parts.slice(1, -1).join(' · ')}</span>
          <span className="sp" />
          <span>{parts[parts.length - 1]}</span>
          {doctorLink}
        </div>
      </section>
    )
  }

  return (
    <OvCard
      title="Needs you"
      note={`${items.length} item${items.length === 1 ? '' : 's'}`}
      className="ov-inbox has"
      flush
      right={doctorLink}
    >
      {items.map((it) => <InboxRow key={it.key} item={it} />)}
    </OvCard>
  )
}

Object.assign(window, { OvNeedsYou })
