import { useState } from 'react'
import { useSettingsFields } from '../../../api/hooks/useSettings'
import { useComponents } from '../../../api/hooks/useComponents'
import { useRestartDriftedSlots, useSetUpdateChannel, useSlotDrift, useUpdateApply, useUpdateCheck, useUpdateJob, useUpdateRollback, useUpdateState, type UpdateChannelName } from '../../../api/hooks/useUpdates'
import { Banner, Button, Card, ConfirmModal, IconButton, Segmented, StateMark, TextInput } from '../../../ui'
import { COPY, text } from '../copy'
import { fill } from '../pending'
import { pinProblem, wantedVersion } from '../pin'
import { Row } from '../Row'

/** Updates: the version on the box, the channel it follows, and the way back. */
export function Updates() {
  const state = useUpdateState()
  const check = useUpdateCheck()
  const apply = useUpdateApply()
  const rollback = useUpdateRollback()
  const setChannel = useSetUpdateChannel()
  const fields = useSettingsFields()
  const drift = useSlotDrift()
  const restartSlots = useRestartDriftedSlots()
  const drifted = drift.data?.count ?? 0
  const [jobId, setJobId] = useState<string | null>(null)
  const [askRollback, setAskRollback] = useState(false)
  const [error, setError] = useState<string | null>(null)
  const [rolledBack, setRolledBack] = useState<string | null>(null)
  const job = useUpdateJob(jobId)
  const components = useComponents()
  const [pin, setPin] = useState('')
  const [askPin, setAskPin] = useState(false)

  const hal0 = state.data?.hal0
  const problem = pinProblem(pin, hal0?.current)
  // The channel list is the backend's own: the enum of the setting that holds it.
  const channelEnum = fields.data?.fields.find((f) => f.path === 'telemetry.channel')?.enum ?? []
  const current = hal0?.channel ?? ''
  const channels = channelEnum.length > 0 ? channelEnum : current ? [current] : []

  const start = async (version?: string) => {
    setError(null)
    try {
      const started = await apply.mutateAsync(version)
      setJobId(started?.id ?? null)
    } catch (e) {
      setError(e instanceof Error && e.message ? e.message : text('guardRefused'))
    }
  }

  return (
    <>
      <Card title={COPY.label.hal0}>
        <Row id="se-version" label={COPY.label.version} desc={COPY.tip.version}>
          <span className="se-mono">{hal0?.current ?? ''}</span>
          <Button
            variant="ghost"
            size="sm"
            icon="refresh"
            pending={check.isPending}
            onClick={() => void check.mutateAsync().catch((e) => setError(e instanceof Error ? e.message : text('failed')))}
          >
            {COPY.action.check}
          </Button>
        </Row>
        {hal0?.available ? (
          <Row id="se-available" label={text('updateAvail')} desc={COPY.tip.updateAvail}>
            <span className="se-mono">{hal0.available}</span>
            <Button variant="primary" size="sm" pending={apply.isPending} onClick={() => void start()}>
              {COPY.action.update}
            </Button>
          </Row>
        ) : null}
        {hal0?.revoked ? (
          <Row id="se-withdrawn" label={text('withdrawn')} desc={COPY.tip.withdrawn}>
            <StateMark tone="warn" tip={text('withdrawn')} />
            <span className="se-mono">{hal0.revoked_version ?? ''}</span>
            {hal0.revoked_reason ? <span className="se-dim">{hal0.revoked_reason}</span> : null}
          </Row>
        ) : null}
        <Row id="se-pin" label={COPY.label.pin} desc={COPY.tip.pin}>
          <TextInput value={pin} onChange={setPin} placeholder={text('pinHint')} mono label={COPY.label.pin} />
          <Button variant="ghost" size="sm" disabled={pin.trim() === '' || problem !== null || apply.isPending} onClick={() => setAskPin(true)}>
            {COPY.action.pin}
          </Button>
          {pin.trim() === '' ? <span className="se-dim">{text('pinNeedsVersion')}</span> : null}
          {problem ? <span className="se-dim" role="note">{text(problem === 'installed' ? 'pinInstalled' : 'pinMalformed')}</span> : null}
        </Row>
        {job.job ? (
          <Row id="se-job" label={text('updateProgress')}>
            <StateMark tone={job.job.state === 'failed' ? 'err' : job.terminal ? 'ok' : 'live'} tip={job.job.state} />
            {job.job.error ? <span className="se-dim">{job.job.error}</span> : null}
          </Row>
        ) : null}
        {drifted > 0 ? (
          <Row id="se-slotsrestart" label={fill(text('slotsNeedRestart'), { n: drifted })} desc={COPY.tip.slotsRestart}>
            <IconButton icon="refresh" label={COPY.action.restartSlots} pending={restartSlots.isPending} onClick={() => void restartSlots.mutateAsync(undefined).catch(() => undefined)} />
          </Row>
        ) : null}
        {error ? <Banner tone="err" title={error} /> : null}
      </Card>

      <Card title={COPY.label.channel} tip={COPY.tip.channel}>
        <Row id="se-channel" label={text('channelRow')} desc={COPY.tip.channel}>
          <Segmented
            label={COPY.label.channel}
            value={current}
            options={channels.map((c) => ({ value: c, label: c }))}
            onChange={(v) => void setChannel.mutateAsync(v as UpdateChannelName).catch((e) => setError(e instanceof Error ? e.message : text('failed')))}
          />
        </Row>
      </Card>

      <Card title={COPY.label.rollback}>
        {rolledBack ? <Banner tone={rolledBack === 'done' ? 'ok' : 'warn'} title={text(rolledBack === 'done' ? 'rollbackDoneNow' : 'rollbackDone')} /> : null}
        <Row id="se-rollback" label={text('rollbackRow')} desc={COPY.tip.rollback}>
          <Button variant="ghost" size="sm" onClick={() => setAskRollback(true)}>
            {COPY.action.rollback}
          </Button>
        </Row>
      </Card>

      <Card title={COPY.label.components} tip={COPY.tip.components}>
        {components.isError ? <Banner tone="err" title={text('componentsFailed')} /> : null}
        {(components.data?.components ?? []).map((c) => (
          <Row key={c.id} id={`se-comp-${c.id}`} label={c.name} desc={c.note ?? c.error ?? undefined}>
            <span className="se-mono">{c.installed ?? text('notInstalled')}</span>
            {c.pinned && c.pinned !== c.installed ? <span className="se-dim" title={c.pinned}>{fill(text('pinnedTo'), { version: wantedVersion(c.pinned) })}</span> : null}
            <StateMark tone={c.status === 'converged' || c.status === 'ok' ? 'ok' : c.status === 'failed' || c.status === 'broken' ? 'err' : 'warn'} tip={c.status} />
          </Row>
        ))}
      </Card>

      <ConfirmModal
        title={fill(text('pinTitle'), { version: pin.trim() })}
        open={askPin}
        onClose={() => setAskPin(false)}
        onConfirm={async () => {
          await start(pin.trim())
          setAskPin(false)
        }}
        confirmLabel={COPY.action.pin}
      >
        <p>{text('pinAsk')}</p>
        {hal0?.revoked && hal0.revoked_version && pin.trim() === hal0.revoked_version ? (
          <Banner tone="warn" title={fill(text('pinWithdrawn'), { version: hal0.revoked_version })} />
        ) : null}
      </ConfirmModal>

      <ConfirmModal
        title={text('rollbackTitle')}
        open={askRollback}
        onClose={() => setAskRollback(false)}
        onConfirm={async () => {
          try {
            const r = await rollback.mutateAsync()
            setError(null)
            // The route never restarts hal0; only an explicit false means the tree now serving is the kept one.
            setRolledBack(r?.restart_required === false ? 'done' : 'restart')
          } catch (e) {
            setRolledBack(null)
            setError(fill(text('rollbackFailed'), { message: e instanceof Error && e.message ? e.message : text('rollbackUnavailable') }))
          }
          setAskRollback(false)
        }}
        confirmLabel={COPY.action.rollback}
      >
        <p>{hal0?.current ? fill(text('rollbackAsk'), { version: hal0.current }) : text('rollbackAskNoVersion')}</p>
      </ConfirmModal>
    </>
  )
}
