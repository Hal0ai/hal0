import { useState } from 'react'
import { useSlotActivity } from '../../api/hooks/useSlotActivity'
import { useSlots } from '../../api/hooks/useSlots'
import { useStatsSummary } from '../../api/hooks/useStatsSummary'
import { useRoute, type Route } from '../../app/route'
import { AgentMark, Card, Drawer, EmptyState, KeyValue, ListGrid, Segmented, SlotPill, Unavailable, count, type Column } from '../../ui'
import { token } from '../../ui/tokens'
import { COPY } from './copy'
import { withParam } from './params'
import { slotKind } from './rows'
import { usageBuckets, usageBy, usageRows, usageUnavailable, usageWindow, statsToUsage, type UsageBy, type UsageRow, type UsageWindow } from './usage'

export interface UsageTabProps {
  route: Route
}

/** The per-slot rollup only covers the last hour; the longer windows have no per-slot answer. */
export function slotWindowMissing(window: UsageWindow): boolean {
  return window !== '1h'
}

function UsageChart({ points }: { points: { ts: string; tokens: number }[] }) {
  const fill = token('accent')
  const max = Math.max(1, ...points.map((p) => p.tokens))
  const w = 720
  const h = 120
  const bw = points.length > 0 ? w / points.length : w
  return (
    <svg className="ac-chart" viewBox={`0 0 ${w} ${h}`} preserveAspectRatio="none" role="img" aria-label={COPY.tip.usageTokens}>
      {points.map((p, i) => {
        const bh = (p.tokens / max) * (h - 4)
        return <rect key={`${i}-${p.ts}`} x={i * bw} y={h - bh} width={Math.max(1, bw - 2)} height={bh} fill={fill} />
      })}
    </svg>
  )
}

export function UsageTab({ route }: UsageTabProps) {
  const [, go] = useRoute()
  const [open, setOpen] = useState<string | null>(null)
  const window = usageWindow(route.params.window)
  const by = usageBy(route.params.by)
  const summary = useStatsSummary(window)
  const slotActivity = useSlotActivity('1h')
  const slotQuery = useSlots()
  const stats = statsToUsage(summary.data, slotActivity.data)
  const rows = usageRows(stats, by)
  const kinds = new Map((slotQuery.data ?? []).map((s) => [s.name, slotKind(s)]))

  const who = (r: UsageRow) => {
    if (by === 'slot') return <SlotPill slot={r.key} kind={kinds.get(r.key) ?? 'model'} />
    if (by === 'agent') return <AgentMark name={r.key} />
    return <span className="ac-cut">{r.key}</span>
  }

  const columns: Column<UsageRow>[] = [
    { key: 'who', header: COPY.header.who, kind: 'text', cell: who, tip: (r) => r.key, phone: 'line' },
    {
      key: 'tokens',
      header: COPY.header.tokens,
      kind: 'num',
      cell: (r) => (r.tokens === null ? '' : count(r.tokens)),
      tip: (r) => (r.tokens === null ? '' : String(r.tokens)),
      phone: 1,
    },
    { key: 'requests', header: COPY.header.requests, kind: 'num', cell: (r) => count(r.requests), tip: (r) => String(r.requests), phone: 'drop' },
    { key: 'errors', header: COPY.header.errors, kind: 'num', cell: (r) => count(r.errors), tip: (r) => String(r.errors), phone: 'drop' },
    {
      key: 'p50',
      header: COPY.header.p50,
      kind: 'num',
      cell: (r) => (r.p50 === null ? '' : String(r.p50)),
      tip: (r) => (r.p50 === null ? '' : `${r.p50} ms`),
      phone: 'drop',
    },
    {
      key: 'p95',
      header: COPY.header.p95,
      kind: 'num',
      cell: (r) => (r.p95 === null ? '' : String(r.p95)),
      tip: (r) => (r.p95 === null ? '' : `${r.p95} ms`),
      phone: 'drop',
    },
  ]

  const current = rows.find((r) => r.key === open) ?? null
  const byOptions: { value: UsageBy; label: string }[] = [
    { value: 'slot', label: COPY.label.slot },
    { value: 'agent', label: COPY.label.agent },
    { value: 'model', label: COPY.label.model },
  ]

  return (
    <div className="ac-pg">
      <div className="ac-filters">
        <Segmented
          label={COPY.label.window}
          value={window}
          options={[
            { value: '1h' as const, label: '1h' },
            { value: '24h' as const, label: '24h' },
            { value: '7d' as const, label: '7d' },
          ]}
          onChange={(v) => go(withParam(route, 'window', v))}
        />
        <Segmented
          label={COPY.label.by}
          value={by}
          options={byOptions}
          onChange={(v) => go(withParam(route, 'by', v))}
        />
      </div>

      <div className="ac-kpis">
        <div className="ac-kpi" data-tip={COPY.tip.usageTokens}>
          <b>{stats.totals.tokens === null ? '' : count(stats.totals.tokens)}</b>
          <span>{COPY.header.tokens}</span>
        </div>
        <div className="ac-kpi">
          <b>{count(stats.totals.requests)}</b>
          <span>{COPY.header.requests}</span>
        </div>
        <div className="ac-kpi">
          <b>{count(stats.totals.errors)}</b>
          <span>{COPY.header.errors}</span>
        </div>
      </div>

      <Card title={COPY.label.tokensOver} tip={COPY.tip.usageTokens}>
        <UsageChart points={usageBuckets(summary.data)} />
      </Card>

      <Card title={COPY.label.who} tip={COPY.tip.usageWho}>
        {usageUnavailable(stats, by) ? <Unavailable reason={String(COPY.text.byAgentMissing)} /> : null}
        {by === 'slot' && slotWindowMissing(window) ? <Unavailable reason={String(COPY.text.slotWindowMissing)} /> : null}
        {!usageUnavailable(stats, by) && !(by === 'slot' && slotWindowMissing(window)) ? (
          <ListGrid
            id="usage"
            columns={columns}
            groups={[{ key: 'usage', rows }]}
            rowKey={(r) => r.key}
            onRowClick={(r) => setOpen(r.key)}
            empty={<EmptyState title={String(COPY.text.noUsage)} />}
          />
        ) : null}
      </Card>

      <Drawer title={COPY.label.usage} open={current !== null} onClose={() => setOpen(null)}>
        {current ? (
          <KeyValue
            rows={[
              { label: COPY.header.who, value: current.key },
              { label: COPY.header.tokens, value: current.tokens === null ? '' : count(current.tokens) },
              { label: COPY.header.requests, value: count(current.requests) },
              { label: COPY.header.errors, value: count(current.errors) },
              { label: COPY.header.p50, value: current.p50 === null ? '' : `${current.p50} ms` },
              { label: COPY.header.p95, value: current.p95 === null ? '' : `${current.p95} ms` },
            ]}
          />
        ) : null}
      </Drawer>
    </div>
  )
}
