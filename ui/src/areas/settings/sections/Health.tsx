import { useState } from 'react'
import { useQueryClient } from '@tanstack/react-query'
import { useRoute, type Route } from '../../../app/route'
import { useServices } from '../../../api/hooks/useServices'
import { useServicesHealth, useServiceRepair, type ServiceEntry } from '../../../api/hooks/useServicesHealth'
import { Banner, Button, Card, EmptyState, StateMark } from '../../../ui'
import { COPY, text } from '../copy'
import { Row } from '../Row'

/** A service stopped on purpose (on demand) is idle, not failed. */
export const toneOf = (s: ServiceEntry): 'ok' | 'idle' | 'err' =>
  s.up ? 'ok' : s.state === 'stopped' ? 'idle' : 'err'

const ROW_CLASS = { ok: 'pass', idle: 'idle', err: 'fail' } as const

/** Health: the checks the box answers for itself, and a way to restart what is down. */
export function Health() {
  const health = useServicesHealth()
  const services = useServices()
  const repair = useServiceRepair()
  const qc = useQueryClient()
  const [, go] = useRoute()
  const [error, setError] = useState<string | null>(null)
  const [fixing, setFixing] = useState<string | null>(null)

  const unitFor = (id: string): string | undefined =>
    services.services.find((s) => s.id === id)?.unit ?? undefined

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
                    <Button variant="ghost" size="sm" icon="refresh" pending={fixing === s.id} onClick={() => void fix(s)}>
                      {COPY.action.restart}
                    </Button>
                  ) : null}
                </div>
              </div>
            )
          })}
        </div>
        {error ? <Banner tone="err" title={error} /> : null}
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
