import { useState } from 'react'
import {
  useCommandApprovals,
  useHermesOverview,
  useRepairHermes,
  useRestartGateway,
  useRestartHermes,
  useSetCommandApprovals,
} from '../../api/v2/agents'
import { Banner, Button, ConfirmModal, IconButton, Segmented } from '../../ui'
import { toActivityRuns } from '../../app/links'
import { useRoute } from '../../app/route'
import { COPY, fill } from './copy'
import { HermesStatus } from './HermesStatus'

type Action = () => unknown

/** Stricter first: moving to an earlier mode never needs a confirmation, moving to a later one does. */
const STRICT_FIRST = ['manual', 'smart']

const modeLabel = (m: string) => (m === 'manual' ? String(COPY.label.approvalManual) : String(COPY.label.approvalSmart))

/** Restart, gateway restart, repair and the command-approval mode of the Hermes service. */
export function ServiceSection() {
  const restart = useRestartHermes()
  const gateway = useRestartGateway()
  const repair = useRepairHermes()
  const approvals = useCommandApprovals()
  const setMode = useSetCommandApprovals()
  const [, go] = useRoute()
  const overview = useHermesOverview()
  const pending = overview.status === 'ok' ? Number(overview.data.approvals?.pending ?? 0) : 0
  const [loosen, setLoosen] = useState<string | null>(null)
  const [note, setNote] = useState<string | null>(null)

  const act = async (run: Action, done: string) => {
    setNote(null)
    try {
      await run()
      setNote(done)
    } catch {
      // The hook keeps the message; the banner below shows it.
    }
  }
  const error = restart.error ?? gateway.error ?? repair.error ?? setMode.error
  const data = approvals.status === 'ok' ? approvals.data : null
  const current = data?.effective ?? null
  const modes = data?.allowed ?? []
  const pick = (mode: string) => {
    if (!data || mode === current) return
    if (STRICT_FIRST.indexOf(mode) > STRICT_FIRST.indexOf(current ?? mode)) setLoosen(mode)
    else void setMode.run({ mode }).catch(() => undefined)
  }

  return (
    <section className="agents-section" aria-label={String(COPY.section?.service)}>
      <h3 className="agents-section-title">{String(COPY.section?.service)}</h3>
      <p className="agents-note">{String(COPY.text.serviceWide)}</p>
      <HermesStatus
        mode={current}
        busy={gateway.pending || setMode.pending}
        restartGateway={() => void act(() => gateway.run(), String(COPY.text.restartDone))}
        resync={(mode) => void setMode.run({ mode }).catch(() => undefined)}
      />
      {pending > 0 ? (
        <Button variant="ghost" size="sm" icon="link" onClick={() => { go(toActivityRuns()) }}>
          {fill(String(COPY.text.inboxCount), { count: pending })}
        </Button>
      ) : null}
      <div className="agents-service-actions">
        <IconButton icon="refresh" label={COPY.tip.restartHermes} pending={restart.pending} onClick={() => void act(() => restart.run(), String(COPY.text.restartDone))} />
        <IconButton icon="link" label={COPY.tip.restartGateway} pending={gateway.pending} onClick={() => void act(() => gateway.run(), String(COPY.text.restartDone))} />
        <IconButton icon="tool" label={COPY.tip.repairHermes} pending={repair.pending} onClick={() => void act(() => repair.run(), String(COPY.text.repairQueued))} />
      </div>
      {error ? <Banner tone="err" title={error} /> : null}
      {note && !error ? <p className="agents-note">{note}</p> : null}

      {data ? (
        <div className="agents-approvals">
          <b>{String(COPY.text.approvalsTitle)}</b>
          <Segmented
            label={String(COPY.text.approvalsTitle)}
            value={current ?? ''}
            options={modes.map((m) => ({ value: m, label: modeLabel(m) }))}
            onChange={pick}
          />
          <p className="agents-note">{fill(String(COPY.text.approvalsNow), { mode: current ?? '' })}</p>
          <ul className="agents-approvals-help">
            {modes.map((m) => (
              <li key={m} data-on={m === current ? 'true' : undefined}>
                {String(m === 'manual' ? COPY.text.approvalsManual : COPY.text.approvalsSmart)}
              </li>
            ))}
          </ul>
          {data.in_sync === false && data.rendered ? (
            <p className="agents-note">{fill(String(COPY.text.approvalsDrift), { rendered: data.rendered, effective: data.effective })}</p>
          ) : null}
        </div>
      ) : null}

      <ConfirmModal
        open={loosen !== null}
        title={String(COPY.text.loosenTitle)}
        confirmLabel={String(COPY.action.confirmLoosen)}
        cancelLabel={String(COPY.action.keepApprovals)}
        onClose={() => setLoosen(null)}
        onConfirm={async () => {
          if (loosen) await setMode.run({ mode: loosen })
        }}
      >
        <p>{String(COPY.text.loosenBody)}</p>
      </ConfirmModal>
    </section>
  )
}
