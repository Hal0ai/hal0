import { useState } from 'react'
import { useQueryClient } from '@tanstack/react-query'
import { useServices } from '../../../api/hooks/useServices'
import { useServicesHealth, type ServiceEntry } from '../../../api/hooks/useServicesHealth'
import { ENDPOINTS } from '../../../api/endpoints'
import { Banner, Button, Card, EmptyState, IconButton, ListGrid, StateMark, type Column } from '../../../ui'
import { COPY, text } from '../copy'
import { request } from '../request'
import { Row } from '../Row'

/** A service stopped on purpose (on demand) is idle, not failed. */
export const toneOf = (s: ServiceEntry): 'ok' | 'idle' | 'err' =>
  s.up ? 'ok' : s.state === 'stopped' ? 'idle' : 'err'

/** Health: the checks the box answers for itself, and a way to fix what is down. */
export function Health() {
  const health = useServicesHealth()
  const services = useServices()
  const qc = useQueryClient()
  const [error, setError] = useState<string | null>(null)
  const [fixing, setFixing] = useState<string | null>(null)

  const rows = health.services
  const unitFor = (id: string): string | undefined =>
    services.services.find((s) => s.id === id)?.unit ?? undefined

  const fix = async (row: ServiceEntry) => {
    const unit = unitFor(row.id)
    if (!unit) return
    setFixing(row.id)
    setError(null)
    try {
      await request(ENDPOINTS.installServiceRepair(unit), { method: 'POST' })
      await qc.invalidateQueries({ queryKey: ['services', 'health'] })
    } catch (e) {
      setError(e instanceof Error && e.message ? e.message : text('fixFailed'))
    } finally {
      setFixing(null)
    }
  }

  const columns: Column<ServiceEntry>[] = [
    {
      key: 'state',
      header: '',
      kind: 'mark',
      cell: (s) => (
        <StateMark tone={toneOf(s)} tip={toneOf(s) === 'ok' ? COPY.state.ok : toneOf(s) === 'idle' ? COPY.state.stopped : COPY.state.err} />
      ),
      phone: 'line',
    },
    { key: 'check', header: COPY.header.check, kind: 'text', cell: (s) => s.name, tip: (s) => s.name, phone: 'line' },
    { key: 'detail', header: COPY.header.detail, kind: 'text', cell: (s) => s.detail ?? '', tip: (s) => s.detail ?? '', phone: 1 },
    {
      key: 'actions',
      header: '',
      kind: 'actions',
      cell: (s) =>
        s.up || s.state === 'stopped' || !unitFor(s.id) ? null : (
          <IconButton icon="refresh" label={COPY.action.fix} pending={fixing === s.id} onClick={() => void fix(s)} />
        ),
      tip: (s) => s.name,
      phone: 'drop',
    },
  ]

  return (
    <>
      <Card title={COPY.label.checks} tip={COPY.tip.checks}>
        <div id="se-checks" tabIndex={-1}>
          <ListGrid
            id="health"
            columns={columns}
            groups={[{ key: 'health', rows }]}
            rowKey={(s) => s.id}
            empty={<EmptyState title={text('noChecks')} />}
          />
        </div>
        <Row id="se-run" label={text("runChecks")} desc={COPY.tip.checks}>
          <Button
            variant="ghost"
            size="sm"
            icon="refresh"
            onClick={() => void qc.invalidateQueries({ queryKey: ['services', 'health'] })}
          >
            {COPY.action.run}
          </Button>
        </Row>
        {error ? <Banner tone="err" title={error} /> : null}
      </Card>
    </>
  )
}
