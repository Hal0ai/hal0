import { useState } from 'react'
import { useSlots } from '../../api/hooks/useSlots'
import { useStatsUsage } from '../../api/hooks/useStatsUsage'
import { useRoute, type Route } from '../../app/route'
import { Card, Drawer, EmptyState, KeyValue, ListGrid, Segmented, SlotPill, count, laneOf, type Column } from '../../ui'
import { COPY } from './copy'
import { withParam } from './params'
import { slotKind } from './rows'
import { barWidth, chartSlots, errorShare, usageBars, usageBy, usageRows, usageWindow, USAGE_WINDOWS, type UsageBy, type UsageRow } from './usage'

export interface UsageTabProps {
  route: Route
}

const sec = (ms: number | null) => (ms === null ? '' : (ms / 1000).toFixed(2))
const W = 1000
const H = 280
const LEFT = 56
const BOTTOM = 26

/** Tokens per bucket, stacked by slot. A bar reads its values on hover or focus. */
function UsageChart({ bars, slots, width }: { bars: ReturnType<typeof usageBars>; slots: string[]; width: string }) {
  const max = Math.max(1, ...bars.map((b) => b.total))
  const plotH = H - BOTTOM
  const bw = (W - LEFT) / Math.max(1, bars.length)
  const ticks = [0, 0.25, 0.5, 0.75, 1].map((f) => ({ y: plotH - f * (plotH - 8), v: Math.round(max * f) }))
  const step = Math.max(1, Math.round(bars.length / 5))
  return (
    <>
      <svg className="ac-chart-svg" viewBox={`0 0 ${W} ${H}`} role="img" aria-label={`${COPY.tip.usageTokens} (${width} ${COPY.label.perBar})`}>
        {ticks.map((t) => (
          <g key={t.v}>
            <line className="ac-gl" x1={LEFT} x2={W} y1={t.y} y2={t.y} />
            <text className="ac-tick" x={LEFT - 6} y={t.y + 3} textAnchor="end">{count(t.v)}</text>
          </g>
        ))}
        {bars.map((b, i) => {
          let y = plotH
          return (
            <g key={`${i}-${b.ts}`} className="ac-bar" data-tip={`${new Date(b.ts).toLocaleString()}: ${count(b.total)}`} tabIndex={0}>
              {b.parts.map((p) => {
                const h = (p.tokens / max) * (plotH - 8)
                y -= h
                return h > 0 ? <rect key={p.slot} data-lane={laneOf(p.slot)} x={LEFT + i * bw + 1} y={y} width={Math.max(1, bw - 2)} height={h} /> : null
              })}
              {i % step === 0 ? (
                <text className="ac-tick" x={LEFT + i * bw} y={H - 6}>
                  {new Date(b.ts).toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' })}
                </text>
              ) : null}
            </g>
          )
        })}
      </svg>
      <ul className="ac-legend">
        {slots.map((s) => (
          <li key={s} data-lane={laneOf(s)}>{s}</li>
        ))}
        <li className="ac-note">{`${COPY.label.tokensPer} ${width}`}</li>
      </ul>
    </>
  )
}

export function UsageTab({ route }: UsageTabProps) {
  const [, go] = useRoute()
  const [open, setOpen] = useState<string | null>(null)
  const window = usageWindow(route.params.window)
  const by = usageBy(route.params.by)
  const usage = useStatsUsage(window)
  const slotQuery = useSlots()
  const rows = usageRows(usage.data, by)
  const kinds = new Map((slotQuery.data ?? []).map((s) => [s.name, slotKind(s)]))
  const totals = usage.data?.totals
  const slots = chartSlots(usage.data)
  const bars = usageBars(usage.data, slots)

  const who = (r: UsageRow) => (by === 'slot' ? <SlotPill slot={r.key} kind={kinds.get(r.key) ?? 'model'} /> : <span className="ac-cut">{r.key}</span>)
  type Phone = Column<UsageRow>['phone']
  function num(key: string, header: string, cell: (r: UsageRow) => string, phone: Phone = 'drop'): Column<UsageRow> {
    return { key, header, kind: 'num', cell, tip: cell, phone }
  }
  const columns: Column<UsageRow>[] = [
    { key: 'who', header: by === 'slot' ? COPY.label.slot : COPY.label.model, kind: 'text', cell: who, tip: (r) => r.key, phone: 'line' },
    num('requests', COPY.header.requests, (r) => count(r.requests), 'drop'),
    num('in', COPY.header.tokensIn, (r) => count(r.tokensIn)),
    num('out', COPY.header.tokensOut, (r) => count(r.tokensOut), 1),
    num('speed', COPY.header.speed, (r) => (r.speed === null ? '' : `${Math.round(r.speed)} ${COPY.label.tokS}`)),
    num('ttft', COPY.header.firstToken, (r) => (r.ttft === null ? '' : `${sec(r.ttft)} s`)),
    num('errors', COPY.header.errors, (r) => (r.requests > 0 ? `${count(r.errors)} (${errorShare(r.errors, r.requests)})` : count(r.errors))),
  ]

  const current = rows.find((r) => r.key === open) ?? null
  const tile = (value: string, unit: string, label: string, sub: string, tip?: string) => (
    <div className="ac-kpi" data-tip={tip}>
      <b>{value}{unit ? <i className="ac-unit"> {unit}</i> : null}</b>
      <span>{label}</span>
      {sub ? <small>{sub}</small> : null}
    </div>
  )

  return (
    <div className="ac-pg">
      <div className="ac-filters">
        <Segmented
          label={COPY.label.window}
          value={window}
          options={USAGE_WINDOWS.map((w) => ({ value: w, label: w }))}
          onChange={(v) => go(withParam(route, 'window', v))}
        />
        <span className="ac-note">{usage.data ? `${COPY.label.last} ${COPY.label[`win${window}`]}` : ''}</span>
      </div>

      <div className="ac-kpis ac-kpis-6">
        {tile(totals ? count(totals.tokens_in + totals.tokens_out) : '', '', COPY.header.tokens, totals ? `${count(totals.tokens_in)} ${COPY.label.in} · ${count(totals.tokens_out)} ${COPY.label.out}` : '', String(COPY.tip.usageTokens))}
        {tile(totals ? count(totals.requests) : '', '', COPY.header.requests, '', String(COPY.tip.usageRequests))}
        {tile(totals ? count(totals.errors) : '', '', COPY.header.errors, totals ? `${errorShare(totals.errors, totals.requests)} ${COPY.label.ofRequests}`.trim() : '', String(COPY.tip.usageErrors))}
        {tile(totals?.tps_avg == null ? '' : String(Math.round(totals.tps_avg)), totals?.tps_avg == null ? '' : COPY.label.tokS, COPY.label.avgSpeed, COPY.label.answerSpeed)}
        {tile(sec(totals?.ttft_ms.p50 ?? null), totals?.ttft_ms.p50 == null ? '' : 's', COPY.label.firstTokenLong, totals?.ttft_ms.p95 == null ? '' : `${COPY.label.median} · ${sec(totals.ttft_ms.p95)} s ${COPY.header.p95}`)}
        {tile(sec(totals?.queue_ms.p50 ?? null), totals?.queue_ms.p50 == null ? '' : 's', COPY.label.queueWait, totals?.queue_ms.p95 == null ? '' : `${COPY.label.median} · ${sec(totals.queue_ms.p95)} s ${COPY.header.p95}`)}
      </div>

      <Card title={COPY.label.tokensOver} tip={COPY.tip.usageTokens} actions={<span className="ac-note">{COPY.label.stackedBySlot}</span>}>
        <div className="ac-chart">
          {bars.some((b) => b.total > 0) ? (
            <UsageChart bars={bars} slots={slots} width={barWidth(usage.data?.bucket_s ?? 0)} />
          ) : (
            <EmptyState title={String(COPY.text.noUsage)} />
          )}
        </div>
      </Card>

      <Card
        title={COPY.label.who}
        tip={COPY.tip.usageWho}
        actions={
          <Segmented
            label={COPY.label.by}
            value={by}
            options={[
              { value: 'slot' as UsageBy, label: COPY.label.bySlot },
              { value: 'model' as UsageBy, label: COPY.label.byModel },
            ]}
            onChange={(v) => go(withParam(route, 'by', v))}
          />
        }
      >
        <ListGrid
          id="usage"
          columns={columns}
          groups={[{ key: 'usage', rows }]}
          rowKey={(r) => r.key}
          onRowClick={(r) => setOpen(r.key)}
          empty={<EmptyState title={String(COPY.text.noUsage)} />}
        />
        <p className="ac-note ac-card-foot">{String(COPY.text.byAgentNote)}</p>
      </Card>

      <Drawer title={COPY.label.usage} open={current !== null} onClose={() => setOpen(null)}>
        {current ? (
          <KeyValue
            rows={[
              { label: COPY.header.who, value: current.key },
              { label: COPY.header.requests, value: count(current.requests) },
              { label: COPY.header.tokensIn, value: count(current.tokensIn) },
              { label: COPY.header.tokensOut, value: count(current.tokensOut) },
              { label: COPY.header.speed, value: current.speed === null ? '' : `${current.speed.toFixed(1)} ${COPY.label.tokS}` },
              { label: COPY.header.firstToken, value: current.ttft === null ? '' : `${current.ttft} ms` },
              { label: COPY.header.errors, value: count(current.errors) },
            ]}
          />
        ) : null}
      </Drawer>
    </div>
  )
}
