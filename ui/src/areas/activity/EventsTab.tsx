import { useState } from 'react'
import { useActivityHistorical, useActivityStream } from '../../api/hooks/useActivity'
import { toRunInActivity } from '../../app/links'
import { toHash, useRoute, type Route } from '../../app/route'
import { AgentMark, Button, Card, Chip, Drawer, EmptyState, KeyValue, ListGrid, Select, StateMark, TextInput, relTime, type Column } from '../../ui'
import { COPY } from './copy'
import { buildExport, distinct, eventRows, formatValue, mergeEvents, outcomeTip, outcomeTone, severityOf, whoTip, type EventRow } from './events'
import { withParam } from './params'

export interface EventsTabProps {
  route: Route
}

const MODE_LABEL: Record<string, string> = {
  auto: COPY.label.mergeAuto,
  smart: COPY.label.mergeSmart,
  manual: COPY.label.mergeManual,
}

export function EventsTab({ route }: { route: Route }) {
  const [, go] = useRoute()
  const [open, setOpen] = useState<string | null>(null)
  const now = new Date()
  const filters = {
    category: route.params.category ?? null,
    severity: severityOf(route.params.severity),
    outcome: route.params.outcome ?? null,
    actor: route.params.actor ?? null,
    search: route.params.q ?? null,
  }
  const historical = useActivityHistorical(filters)
  const stream = useActivityStream(filters)
  const records = mergeEvents(historical.data?.records ?? [], stream.records)
  const rows = eventRows(records, now)

  const columns: Column<EventRow>[] = [
    {
      key: 'outcome',
      header: '',
      kind: 'mark',
      cell: (r) => <StateMark tone={outcomeTone(r.record.outcome)} tip={outcomeTip(r.record.outcome)} />,
      phone: 'line',
    },
    { key: 'when', header: COPY.header.when, kind: 'num', cell: (r) => relTime(r.record.ts, now), tip: (r) => r.record.ts, phone: 'drop' },
    {
      key: 'who',
      header: COPY.header.who,
      kind: 'text',
      cell: (r) => (r.actor ? <AgentMark name={r.actor} tip={whoTip(r)} /> : null),
      tip: (r) => whoTip(r),
      phone: 'line',
    },
    { key: 'action', header: COPY.header.action, kind: 'text', cell: (r) => <span className="ac-cut">{r.record.message ?? r.record.action ?? ''}</span>, tip: (r) => r.record.action ?? '', phone: 1 },
    { key: 'target', header: COPY.header.target, kind: 'text', cell: (r) => r.record.target ?? '', tip: (r) => r.record.target ?? '', phone: 'drop' },
    {
      key: 'actions',
      header: '',
      kind: 'actions',
      cell: (r) =>
        r.merge ? (
          <a href={toHash(toRunInActivity(r.record.target ?? ''))} data-tip={COPY.tip.mergeRun}>
            <Chip tone="accent">{MODE_LABEL[r.merge]}</Chip>
          </a>
        ) : null,
      phone: 'drop',
    },
  ]

  const current = rows.find((r) => r.id === open) ?? null
  const categories = distinct(rows, (r) => r.record.category)
  const actors = distinct(rows, (r) => r.record.actor)

  const download = (fmt: 'csv' | 'json') => {
    const content = buildExport(rows, fmt)
    const a = document.createElement('a')
    a.href = `data:text/${fmt};charset=utf-8,${encodeURIComponent(content)}`
    a.download = `hal0-activity.${fmt}`
    document.body.appendChild(a)
    a.click()
    a.remove()
  }

  return (
    <div className="ac-pg">
      <div className="ac-filters">
        <Select
          label={COPY.tip.filterCategory}
          value={route.params.category ?? ''}
          options={[{ value: '', label: COPY.label.all }, ...categories.map((c) => ({ value: c, label: c }))]}
          onChange={(v) => go(withParam(route, 'category', v || null))}
        />
        <Select
          label={COPY.tip.filterSeverity}
          value={route.params.severity ?? ''}
          options={[
            { value: '', label: COPY.label.all },
            { value: 'info', label: COPY.label.info },
            { value: 'warn', label: COPY.label.warn },
            { value: 'error', label: COPY.label.error },
            { value: 'ok', label: COPY.label.ok },
          ]}
          onChange={(v) => go(withParam(route, 'severity', v || null))}
        />
        <Select
          label={COPY.tip.filterOutcome}
          value={route.params.outcome ?? ''}
          options={[
            { value: '', label: COPY.label.all },
            { value: 'ok', label: COPY.label.done },
            { value: 'error', label: COPY.label.failed },
            { value: 'pending', label: COPY.label.pending },
          ]}
          onChange={(v) => go(withParam(route, 'outcome', v || null))}
        />
        <Select
          label={COPY.tip.filterActor}
          value={route.params.actor ?? ''}
          options={[{ value: '', label: COPY.label.all }, ...actors.map((a) => ({ value: a, label: a }))]}
          onChange={(v) => go(withParam(route, 'actor', v || null))}
        />
        <TextInput
          label={COPY.tip.filterSearch}
          value={route.params.q ?? ''}
          placeholder={COPY.tip.filterSearch}
          onChange={(v) => go(withParam(route, 'q', v || null))}
        />
        <div className="ac-spacer" />
        <Button variant="ghost" size="sm" icon="down" onClick={() => download('csv')}>
          {COPY.action.csv}
        </Button>
        <Button variant="ghost" size="sm" icon="down" onClick={() => download('json')}>
          {COPY.action.json}
        </Button>
      </div>

      <Card title={COPY.label.events}>
        <ListGrid
          id="events"
          columns={columns}
          groups={[{ key: 'events', rows }]}
          rowKey={(r) => r.id}
          onRowClick={(r) => setOpen(r.id)}
          empty={<EmptyState title={String(COPY.text.noEvents)} />}
        />
      </Card>

      <Drawer title={COPY.label.events} open={current !== null} onClose={() => setOpen(null)}>
        {current ? (
          <>
            <p className="ac-cut">{current.record.message}</p>
            <KeyValue
              rows={[
                { label: COPY.header.when, value: relTime(current.record.ts, now) },
                { label: COPY.header.who, value: current.actor ?? '' },
                { label: COPY.header.action, value: current.record.action ?? '' },
                { label: COPY.header.target, value: current.record.target ?? '' },
              ]}
            />
            <h4 className="ac-sub">{COPY.tip.eventBefore}</h4>
            <pre className="ac-pre">{formatValue(current.record.before)}</pre>
            <h4 className="ac-sub">{COPY.tip.eventAfter}</h4>
            <pre className="ac-pre">{formatValue(current.record.after)}</pre>
          </>
        ) : null}
      </Drawer>
    </div>
  )
}
