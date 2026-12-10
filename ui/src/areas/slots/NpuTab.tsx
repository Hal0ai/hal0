// The NPU tab (#4628): the status line on top, then the Lanes, Models and Engines & profiles sub-tabs.
// Lanes holds the array band (which AIE columns each lane holds, the activity chart, one row per lane)
// and the FLM and ggml-xdna lane cards with their controls.
//
// Which sub-tab opens: the route's (`#slots/npu/<sub>`) when it names one, else Lanes. A change of
// sub-tab rewrites the URL with replaceState, so Back does not fill up with sub-tabs.
import { useCallback, useEffect, useMemo, useState } from 'react'
import { useAreaQuery } from '../../api/v2'
import { toHash } from '../../app/route'
import { COPY } from './copy'
import { EmptyState, Segmented } from '../../ui'
import { FlmLane } from './FlmLane'
import { GgmlLane } from './GgmlLane'
import { GGML_DRAWER_CLOSED, GgmlSlotDrawer, type GgmlDrawerState } from './GgmlSlotDrawer'
import { NpuBand } from './NpuBand'
import { NpuEnginesPanel } from './NpuEnginesPanel'
import { NpuModelsPanel } from './NpuModelsPanel'
import type { ProfileAction } from './ProfilesTab'
import type { ProfileRow } from './rows'
import type { RuntimeOption } from './profileTyped'
import { npuSlotsOf } from './npuSlots'
import { ROUTES } from './rows'
import { NPU_TABS, npuStatusParts, validNpuTab, type NpuHardware, type NpuOccupancy, type NpuTabId } from './npu'

export const NPU_ROUTES = { occupancy: '/api/npu/occupancy', hardware: '/api/stats/hardware' } as const

export interface NpuTabProps {
  sub?: string
  profiles?: ProfileRow[]
  runtimes?: RuntimeOption[]
  onProfileAction?(action: ProfileAction): void
  onOpenSlot?(name: string): void
}

export function NpuTab({ sub, profiles = [], runtimes = [], onProfileAction = () => undefined, onOpenSlot = () => undefined }: NpuTabProps) {
  const occQ = useAreaQuery<NpuOccupancy>(['npu-occupancy'], NPU_ROUTES.occupancy)
  const hwQ = useAreaQuery<NpuHardware>(['npu-hardware'], NPU_ROUTES.hardware)
  const slotsQ = useAreaQuery<unknown[]>(['slots'], ROUTES.slots)
  const npuSlots = useMemo(() => npuSlotsOf(slotsQ.status === 'ok' ? slotsQ.data : []), [slotsQ])
  const [drawer, setDrawer] = useState<GgmlDrawerState>(GGML_DRAWER_CLOSED)
  const occ = occQ.status === 'ok' ? occQ.data : undefined
  const hw = hwQ.status === 'ok' ? hwQ.data : undefined
  const [tab, setTab] = useState<NpuTabId>(() => validNpuTab(sub) ?? 'lanes')
  useEffect(() => {
    const next = validNpuTab(sub)
    if (next) setTab(next)
  }, [sub])
  // `#slots/npu/<sub>`: the sub-tab the URL names now (replaceState moves the URL without telling the
  // router, so the route's own sub can be behind it).
  useEffect(() => {
    const onHash = () => {
      const m = /^#slots\/npu\/([^/?]+)/.exec(window.location.hash || '')
      const next = m ? validNpuTab(decodeURIComponent(m[1])) : null
      if (next) setTab(next)
    }
    window.addEventListener('hashchange', onHash)
    return () => window.removeEventListener('hashchange', onHash)
  }, [])
  const select = useCallback((next: NpuTabId) => {
    setTab(next)
    try {
      window.history.replaceState(window.history.state, '', toHash({ area: 'slots', tab: 'npu', id: next, params: {} }))
    } catch {
      /* a sandboxed frame refuses; the sub-tab still changes */
    }
  }, [])

  if (occQ.status === 'ok' && occ && !occ.present && (occ.slots ?? []).length === 0) {
    return <EmptyState title={COPY.tip.noNpu} />
  }
  const parts = npuStatusParts(occ, hw)
  return (
    <div className="slots-tab" data-testid="npu-tab">
      <dl className="slots-npu-status" data-testid="npu-status">
        {parts.map((p) => (
          <div key={p.k} className={p.tone ? `slots-npu-part is-${p.tone}` : 'slots-npu-part'}>
            <dt>{p.k}</dt>
            <dd>{p.v}</dd>
          </div>
        ))}
      </dl>
      <Segmented as="tabs" label={COPY.tab.npu} value={tab} options={NPU_TABS.map((t) => ({ value: t.id, label: t.label }))} onChange={select} />
      {tab === 'models' ? (
        <NpuModelsPanel xdnaSlots={new Set((occ?.slots ?? []).filter((s) => s.engine === 'xdna').map((s) => s.name))} onOpenSlot={onOpenSlot} onNewSlot={(model) => setDrawer({ open: true, mode: 'create', initialModel: model })} imageMissing={occ?.npu_engines?.xdna?.pulled === false} />
      ) : tab === 'engines' ? (
        <NpuEnginesPanel occ={occ} hw={hw} profiles={profiles} runtimes={runtimes} onProfileAction={onProfileAction} onOpenSlot={onOpenSlot} />
      ) : (
        <>
          <NpuBand occ={occ} hw={hw} slots={npuSlots} onFix={() => select('engines')} />
          <div className="slots-lanes" data-testid="npu-lane-cards">
            <FlmLane slots={npuSlots} onOpenSlot={onOpenSlot} />
            <GgmlLane slots={npuSlots} occ={occ} hw={hw} onNew={() => setDrawer({ open: true, mode: 'create' })} onEdit={(slot) => setDrawer({ open: true, mode: 'edit', slot })} />
          </div>
        </>
      )}
      <GgmlSlotDrawer state={drawer} onClose={() => setDrawer((d) => ({ ...d, open: false }))} />
    </div>
  )
}
