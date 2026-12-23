import { useState } from 'react'
import { useQueryClient } from '@tanstack/react-query'
import { useRoute, type Route } from '../../../app/route'
import { useServiceAction, useServices } from '../../../api/hooks/useServices'
import { useDoctor, type DoctorDiagnosis } from '../../../api/hooks/useDoctor'
import { useServicesHealth, useServiceRepair, type ServiceEntry } from '../../../api/hooks/useServicesHealth'
import { DiagnosticsBundle } from '../../../features/diagnostics/DiagnosticsBundle'
import { Banner, Button, Card, ConfirmModal, EmptyState, IconButton, StateMark } from '../../../ui'
import { COPY, text } from '../copy'
import { fill } from '../pending'
import { Row } from '../Row'

/** A service stopped on purpose (on demand) is idle, not failed. */
export const toneOf = (s: ServiceEntry): 'ok' | 'idle' | 'err' =>
  s.up ? 'ok' : s.state === 'stopped' ? 'idle' : 'err'

const ROW_CLASS = { ok: 'pass', idle: 'idle', err: 'fail' } as const

const DOCTOR_CLASS: Record<string, string> = { info: 'pass', warn: 'warn', fail: 'fail', critical: 'fail' }
const SEVERITY_WORD: Record<string, string> = { critical: 'sevCritical', fail: 'sevFail', warn: 'sevWarn' }
const DOCTOR_TONE: Record<string, 'ok' | 'warn' | 'err'> = { info: 'ok', warn: 'warn', fail: 'err', critical: 'err' }

function DoctorRow({ d }: { d: DoctorDiagnosis }) {
  const tone = DOCTOR_TONE[d.severity] ?? 'warn'
  return (
    <div className={`se-hrow ${DOCTOR_CLASS[d.severity] ?? 'warn'}`} id={`se-d-${d.id}`}>
      <span className="se-gl">
        <StateMark tone={tone} tip={tone === 'ok' ? COPY.state.ok : tone === 'warn' ? COPY.state.warn : COPY.state.err} />
      </span>
      <div>
        <b>{d.summary}</b>
        {SEVERITY_WORD[d.severity] ? <span className="se-dim"> · {text(SEVERITY_WORD[d.severity])}</span> : null}
        {d.detail ? <div className="f">{d.detail}</div> : null}
        {d.next_steps.length > 0 ? (
          <div className="f">
            {text('doctorFix')}:
            {d.next_steps.map((n, i) => (
              <div key={i}>
                {n.label}
                {n.target && n.target !== n.label ? <span className={n.kind === 'command' ? 'se-mono' : undefined}>: {n.target}</span> : null}
              </div>
            ))}
          </div>
        ) : null}
      </div>
    </div>
  )
}

/** Health: the checks the box answers for itself, and a way to restart what is down. */
export function Health() {
  const health = useServicesHealth()
  const services = useServices()
  const repair = useServiceRepair()
  const qc = useQueryClient()
  const [, go] = useRoute()
  const [error, setError] = useState<string | null>(null)
  const [fixing, setFixing] = useState<string | null>(null)
  const act = useServiceAction()
  const [ask, setAsk] = useState<{ id: string; name: string; action: 'stop' | 'restart' } | null>(null)
  const [doctorOn, setDoctorOn] = useState(false)
  const doctor = useDoctor(doctorOn)

  const unitFor = (id: string): string | undefined =>
    services.services.find((s) => s.id === id)?.unit ?? undefined

  const actionsFor = (id: string): string[] => services.services.find((x) => x.id === id)?.actions ?? []

  /** Runs one systemctl verb on a service. The route answers 200 with ok=false when the verb did not take. */
  const verb = async (id: string, action: string) => {
    const r = await act.mutateAsync({ id, action })
    if (!r.ok) throw new Error(r.message || text('actionFailed'))
    await qc.invalidateQueries({ queryKey: ['services', 'health'] })
  }

  const quick = async (id: string, action: string) => {
    setError(null)
    try {
      await verb(id, action)
    } catch (e) {
      setError(e instanceof Error && e.message ? e.message : text('actionFailed'))
    }
  }

  const refetch = () => qc.invalidateQueries({ queryKey: ['services', 'health'] })

  const fix = async (row: ServiceEntry) => {
    const unit = unitFor(row.id)
    if (!unit) return
    setFixing(row.id)
    setError(null)
    try {
      await repair.mutateAsync(unit)
      await refetch()
    } catch (e) {
      setError(e instanceof Error && e.message ? e.message : text('fixFailed'))
    } finally {
      setFixing(null)
    }
  }

  const run = (
    <span id="se-run">
      <Button variant="ghost" size="sm" icon="refresh" onClick={() => void refetch()}>
        {COPY.action.run}
      </Button>
    </span>
  )

  const runDoctor = () => {
    if (!doctorOn) setDoctorOn(true)
    else void doctor.refetch()
  }
  const findings = (doctor.data?.diagnoses ?? []).filter((d) => d.severity !== 'info')

  return (
    <>
      <Card title={COPY.label.checks} tip={COPY.tip.checks} actions={run}>
        <div id="se-checks" tabIndex={-1}>
          {health.services.length === 0 ? <EmptyState title={text('noChecks')} /> : null}
          {health.services.map((s) => {
            const tone = toneOf(s)
            const canFix = tone === 'err' && Boolean(unitFor(s.id))
            return (
              <div className={`se-hrow ${ROW_CLASS[tone]}`} id={`se-h-${s.id}`} key={s.id}>
                <span className="se-gl">
                  <StateMark tone={tone} tip={tone === 'ok' ? COPY.state.ok : tone === 'idle' ? COPY.state.stopped : COPY.state.err} />
                </span>
                <div>
                  <b>{s.name}</b>
                  {s.detail ? <div className="f">{s.detail}</div> : null}
                </div>
                <div className="acts">
                  {canFix ? (
                    <IconButton icon="tool" label={`${COPY.action.fix} ${s.name}`} pending={fixing === s.id} onClick={() => void fix(s)} />
                  ) : null}
                  {actionsFor(s.id).includes('start') && tone !== 'ok' ? (
                    <IconButton icon="play" label={`${COPY.action.start} ${s.name}`} pending={act.isPending && act.variables?.id === s.id} onClick={() => void quick(s.id, 'start')} />
                  ) : null}
                  {actionsFor(s.id).includes('stop') && tone === 'ok' ? (
                    <IconButton icon="stop" label={`${COPY.action.stop} ${s.name}`} onClick={() => setAsk({ id: s.id, name: s.name, action: 'stop' })} />
                  ) : null}
                  {actionsFor(s.id).includes('restart') ? (
                    <IconButton icon="refresh" label={`${COPY.action.restart} ${s.name}`} onClick={() => setAsk({ id: s.id, name: s.name, action: 'restart' })} />
                  ) : null}
                </div>
              </div>
            )
          })}
        </div>
        {error ? <Banner tone="err" title={error} /> : null}
      </Card>
      <Card
        title={COPY.label.doctor}
        tip={COPY.tip.doctor}
        actions={
          <span id="se-doctor-run">
            <Button variant="ghost" size="sm" icon="refresh" pending={doctor.isFetching} onClick={runDoctor}>
              {COPY.action.runDoctor}
            </Button>
          </span>
        }
      >
        <div id="se-doctor" tabIndex={-1}>
          {!doctorOn ? <EmptyState title={text('doctorNotRun')} /> : null}
          {doctor.isError ? <Banner tone="err" title={doctor.error instanceof Error && doctor.error.message ? doctor.error.message : text('doctorFailed')} /> : null}
          {doctor.data ? (
            <>
              <Row id="se-doctor-verdict" label={fill(text('doctorVerdict'), { verdict: doctor.data.verdict })}>
                {findings.length === 0 ? <span className="se-dim">{text('doctorClean')}</span> : null}
              </Row>
              {findings.map((d) => (
                <DoctorRow d={d} key={d.id} />
              ))}
            </>
          ) : null}
        </div>
      </Card>
      <ConfirmModal
        title={ask ? fill(text(ask.action === 'stop' ? 'stopTitle' : 'restartTitle'), { name: ask.name }) : ''}
        open={ask !== null}
        onClose={() => setAsk(null)}
        onConfirm={async () => {
          if (!ask) return
          await verb(ask.id, ask.action)
          setAsk(null)
        }}
        confirmLabel={ask?.action === 'stop' ? COPY.action.stop : COPY.action.restart}
      >
        <p>{text(ask?.action === 'stop' ? 'stopAsk' : 'restartAsk')}</p>
        {ask?.action === 'stop' && ask.id === 'hermes' ? <p>{text('stopHermes')}</p> : null}
        {ask?.action === 'stop' && ask.id === 'hindsight' ? <p>{text('stopHindsight')}</p> : null}
      </ConfirmModal>
      <Card title={COPY.label.bundle}>
        <div id="se-bundle" tabIndex={-1}>
          <DiagnosticsBundle />
        </div>
      </Card>
      <Card title={COPY.label.logs}>
        <Row id="se-logs" label={text('logsRow')} desc={text('logsDesc')}>
          <Button variant="ghost" size="sm" icon="right" onClick={() => go({ area: 'activity', params: {} } as Route)}>
            {text('logsGo')}
          </Button>
        </Row>
      </Card>
    </>
  )
}
