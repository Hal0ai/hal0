// The NPU array band (Slots, NPU, Lanes, top), ported from the 1.9 ArrayBand.jsx and NpuActivity.jsx
// (#4628): the duty gauge, the claimed columns, the throughput and the 4 by 8 AIE grid; beside them the
// token rate per lane over 5m, 15m or 1h, stacked, the NPU duty strip, and one row per lane. Every
// readout is a real field or a dash. The grid shows ALLOCATED columns, never per-tile load.
import { useMemo, useState } from 'react'
import { useAreaQuery } from '../../api/v2'
import { AieGrid, Banner, Button, Gauge, Segmented, StackedChart, ListGrid, type AieOwner, type Column } from '../../ui'
import { COPY, say } from './copy'
import { columnsSub, arrayHolders, arrayOwners, arrayShared, NPU_COLS, npuHolders, type NpuHardware, type NpuOccupancy } from './npu'
import {
  ACTIVITY_WINDOWS, CHART_H, ageLabel, activityLevel, dutyCells, fmtMs, fmtRate, npuLaneRows, npuToks, stackSeries, windowTicks,
  type ActivityWindow, type NpuLaneRow, type SlotActivity,
} from './npuActivity'
import type { NpuSlot } from './npuSlots'

export const ACTIVITY_ROUTE = '/api/stats/activity'

/** The hue of each engine: FLM in the embeddings lane colour, ggml-xdna in the memory one. */
const ENGINE_HUE = { flm: 'var(--lane-embed)', xdna: 'var(--lane-memory)' } as const

const laneColumns: Column<NpuLaneRow>[] = [
  {
    key: 'lane', header: COPY.header.lane, kind: 'text', phone: 'line',
    cell: (l) => <span className="slots-npu-lane-name">{l.name}<small>{l.engine === 'xdna' ? COPY.label.ggLane : COPY.label.npuFlm}</small></span>,
    tip: (l) => l.name,
  },
  { key: 'model', header: COPY.header.model, kind: 'text', phone: 1, cell: (l) => `${l.role} · ${l.model ?? COPY.label.dash}`, tip: (l) => `${l.role} · ${l.model ?? ''}` },
  { key: 'cols', header: COPY.header.columns, kind: 'num', phone: 'drop', cell: (l) => l.cols },
  { key: 'rate', header: COPY.header.rate, kind: 'num', phone: 'line', cell: (l) => fmtRate(l.nowToks) },
  { key: 'peak', header: COPY.header.peak, kind: 'num', phone: 'drop', cell: (l) => (l.activity ? fmtRate(l.activity.peak_tps) : COPY.label.dash) },
  { key: 'req', header: COPY.header.requests, kind: 'num', phone: 2, cell: (l) => (l.activity ? `${l.activity.requests}${l.activity.errors ? ` · ${l.activity.errors} ${COPY.label.errWord}` : ''}` : COPY.label.dash) },
  { key: 'ttft', header: COPY.header.latency, kind: 'num', phone: 'drop', cell: (l) => fmtMs(l.activity?.ttft_p50_ms) },
  { key: 'used', header: COPY.header.used, kind: 'num', phone: 3, cell: (l) => ageLabel(l.lastUsedAge) },
]

export interface NpuBandProps {
  occ: NpuOccupancy | undefined
  hw: NpuHardware | undefined
  slots: readonly NpuSlot[]
  /** Open the Engines and profiles sub-tab, where the power mode fix lives. */
  onFix(): void
}

export function NpuBand({ occ, hw, slots, onFix }: NpuBandProps) {
  const [win, setWin] = useState<ActivityWindow>('15m')
  const [focus, setFocus] = useState<string | null>(null)
  const actQ = useAreaQuery<SlotActivity>(['stats', 'activity', win], `${ACTIVITY_ROUTE}?window=${win}`, { refetchMs: win === '5m' ? 5000 : 15000 })
  const act = actQ.status === 'ok' ? actQ.data : undefined

  const holders = useMemo(() => arrayHolders(occ?.slots), [occ?.slots])
  const owners = useMemo(() => arrayOwners(holders), [holders])
  const shared = arrayShared(holders)
  // One painted object per holder: the grid merges a slot's columns by identity.
  const painted = useMemo(() => {
    const seen = new Map<string, AieOwner>()
    return owners.map((o) => {
      if (!o) return null
      if (!seen.has(o.name)) seen.set(o.name, { name: o.name, serving: o.serving, hue: ENGINE_HUE[o.engine] })
      return seen.get(o.name) ?? null
    })
  }, [owners])

  const byName = useMemo(() => slots.map((s) => ({ name: s.name, toks: s.toks })), [slots])
  const laneRows = useMemo(() => npuLaneRows(occ?.slots, byName, act?.slots, shared), [occ?.slots, byName, act, shared])
  const chartLanes = (occ?.slots ?? []).map((o) => ({ name: o.name, engine: o.engine === 'xdna' ? ('xdna' as const) : ('flm' as const) }))
  const hueOf = Object.fromEntries(chartLanes.map((l) => [l.name, ENGINE_HUE[l.engine]]))

  const colsAvailable = occ?.columns_available !== false
  const colsTotal = occ?.cols_total || NPU_COLS
  const colsUsed = typeof occ?.cols_used === 'number' ? occ.cols_used : null
  const dutyPct = typeof hw?.npu_util === 'number' ? hw.npu_util * 100 : null
  const tps = npuToks(slots)
  const level = activityLevel(dutyPct, tps ?? 0)

  // Every NPU lane that moved tokens in the window gets a band, one stopped since included.
  const series = chartLanes.filter((l) => act?.slots?.[l.name]?.tps.some((v) => v > 0)).map((l) => ({ key: l.name, values: act?.slots?.[l.name]?.tps ?? [] }))
  const stacked = stackSeries(series, CHART_H)
  const bands = stacked.paths.map((p) => ({ ...p, hue: hueOf[p.key] ?? ENGINE_HUE.flm }))
  const duty = dutyCells(act?.fleet?.npu_util)

  const pmode = typeof hw?.npu_pmode === 'string' && hw.npu_pmode ? hw.npu_pmode : null
  const xdnaUp = npuHolders(occ?.slots).some((s) => s.engine === 'xdna')
  const pmodeWarn = xdnaUp && pmode && pmode !== 'turbo' ? pmode : null
  const sharedWarning = typeof occ?.shared_warning === 'string' && occ.shared_warning ? occ.shared_warning : null
  const foot = shared ? say('npuSharedFoot') : say('npuAllocatedFoot')

  return (
    <div className="slots-npu-bandwrap">
      {sharedWarning ? <Banner tone="warn" title={sharedWarning} /> : null}
      {pmodeWarn ? <Banner tone="warn" title={`${say('npuPmodeWarn')} (${pmodeWarn})`} action={<Button variant="ghost" size="sm" onClick={onFix}>{COPY.action.howToFix}</Button>} /> : null}
      <div className="slots-npu-band" data-testid="npu-array-band">
        <Gauge pct={dutyPct} label={COPY.label.npuDuty} sub={columnsSub(occ)} />
        <div className="slots-npu-stats">
          <div><b>{colsAvailable && colsUsed !== null ? colsUsed : COPY.label.dash}<small>{`/${colsTotal}`}</small></b><span>{COPY.label.columnsWord}</span></div>
          <div><b>{tps ?? COPY.label.dash}<small>{COPY.label.tokPerS}</small></b><span>{COPY.label.throughput}</span></div>
        </div>
        <div className="slots-npu-grid">
          <AieGrid owners={painted} available={colsAvailable} act={level} shared={shared} freeLabel={COPY.label.freeWord} label={columnsSub(occ)} />
          <p className="slots-note" data-testid="npu-array-foot">{foot}</p>
        </div>
      </div>
      <section className="slots-npu-activity" data-testid="npu-activity" aria-label={COPY.label.activityWord}>
        <div className="slots-npu-activity-head">
          <h3 className="slots-npu-head">{COPY.label.activityWord}</h3>
          <span className="slots-note">{say('npuActivityNote')}</span>
          <span className="slots-role-gap" />
          <Segmented label={COPY.label.timeWindow} value={win} options={ACTIVITY_WINDOWS.map((w) => ({ value: w, label: w }))} onChange={setWin} />
        </div>
        <StackedChart
          bands={bands}
          focus={focus}
          yMax={stacked.yMax}
          empty={actQ.status === 'unavailable' ? say('npuActivityFailed') : actQ.status === 'loading' ? COPY.label.dash : say('npuNoTraffic')}
          ticks={windowTicks(win)}
          label={COPY.label.activityWord}
          strip={duty ? { cells: duty, hue: 'var(--lane-embed)', tip: COPY.tip.npuDutyStrip } : null}
        />
        <ListGrid<NpuLaneRow>
          id="npulanes"
          columns={laneColumns}
          groups={[{ key: 'lanes', rows: laneRows }]}
          rowKey={(l) => l.name}
          onRowClick={(l) => setFocus((f) => (f === l.name ? null : l.name))}
          empty={<p className="slots-note">{COPY.tip.npuIdle}</p>}
        />
      </section>
    </div>
  )
}
