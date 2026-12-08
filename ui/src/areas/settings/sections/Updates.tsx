import { useState } from 'react'
import { useSettingsFields } from '../../../api/hooks/useSettings'
import { useSetUpdateChannel, useUpdateApply, useUpdateCheck, useUpdateJob, useUpdateRollback, useUpdateState, type UpdateChannelName } from '../../../api/hooks/useUpdates'
import { Banner, Button, Card, ConfirmModal, Segmented, StateMark } from '../../../ui'
import { COPY, text } from '../copy'
import { Row } from '../Row'

/** Updates: the version on the box, the channel it follows, and the way back. */
export function Updates() {
  const state = useUpdateState()
  const check = useUpdateCheck()
  const apply = useUpdateApply()
  const rollback = useUpdateRollback()
  const setChannel = useSetUpdateChannel()
  const fields = useSettingsFields()
  const [jobId, setJobId] = useState<string | null>(null)
  const [askRollback, setAskRollback] = useState(false)
  const [error, setError] = useState<string | null>(null)
  const job = useUpdateJob(jobId)

  const hal0 = state.data?.hal0
  // The channel list is the backend's own: the enum of the setting that holds it.
  const channelEnum = fields.data?.fields.find((f) => f.path === 'telemetry.channel')?.enum ?? []
  const current = hal0?.channel ?? ''
  const channels = channelEnum.length > 0 ? channelEnum : current ? [current] : []

  const start = async () => {
    setError(null)
    try {
      const started = await apply.mutateAsync()
      setJobId(started?.id ?? null)
    } catch (e) {
      setError(e instanceof Error && e.message ? e.message : text('guardRefused'))
    }
  }

  return (
    <>
      <Card title={COPY.label.version}>
        <Row id="se-version" label={COPY.label.version} tip={COPY.tip.version}>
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
          <Row id="se-available" label={COPY.action.update} tip={COPY.tip.version}>
            <span className="se-mono">{hal0.available}</span>
            <Button variant="primary" size="sm" pending={apply.isPending} onClick={() => void start()}>
              {COPY.action.update}
            </Button>
          </Row>
        ) : null}
        {job.job ? (
          <Row id="se-job" label={COPY.action.update} tip={COPY.tip.version}>
            <StateMark tone={job.job.state === 'failed' ? 'err' : job.terminal ? 'ok' : 'live'} tip={job.job.state} />
            {job.job.error ? <span className="se-dim">{job.job.error}</span> : null}
          </Row>
        ) : null}
        {error ? <Banner tone="err" title={error} /> : null}
      </Card>

      <Card title={COPY.label.channel} tip={COPY.tip.channel}>
        <Row id="se-channel" label={COPY.label.channel} tip={COPY.tip.channel}>
          <Segmented
            label={COPY.label.channel}
            value={current}
            options={channels.map((c) => ({ value: c, label: c }))}
            onChange={(v) => void setChannel.mutateAsync(v as UpdateChannelName).catch((e) => setError(e instanceof Error ? e.message : text('failed')))}
          />
        </Row>
      </Card>

      <Card title={COPY.action.rollback}>
        <Row id="se-rollback" label={COPY.action.rollback} tip={COPY.tip.rollback}>
          <Button variant="ghost" size="sm" onClick={() => setAskRollback(true)}>
            {COPY.action.rollback}
          </Button>
        </Row>
      </Card>

      <ConfirmModal
        title={text('rollbackTitle')}
        open={askRollback}
        onClose={() => setAskRollback(false)}
        onConfirm={async () => {
          try {
            await rollback.mutateAsync()
            setError(null)
          } catch (e) {
            setError(e instanceof Error && e.message ? e.message : text('rollbackUnavailable'))
          }
          setAskRollback(false)
        }}
        confirmLabel={COPY.action.rollback}
      >
        <p>{text('rollbackAsk')}</p>
      </ConfirmModal>
    </>
  )
}
