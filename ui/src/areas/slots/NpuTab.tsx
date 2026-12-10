// The NPU tab (#4628), Lanes panel: the status line, the array band (which AIE columns each lane holds)
// and one row per lane, the FLM lane with its controls, plus the Models and Engines & profiles panels.
import { useMemo, useState } from 'react'
import { useAreaQuery } from '../../api/v2'
import { COPY } from './copy'
import { EmptyState } from '../../ui'
import { FlmLane } from './FlmLane'
import { GgmlLane } from './GgmlLane'
import { GGML_DRAWER_CLOSED, GgmlSlotDrawer, type GgmlDrawerState } from './GgmlSlotDrawer'
import { NpuEnginesPanel } from './NpuEnginesPanel'
import { NpuModelsPanel } from './NpuModelsPanel'
import type { ProfileAction } from './ProfilesTab'
import type { ProfileRow } from './rows'
import type { RuntimeOption } from './profileTyped'
import { npuSlotsOf } from './npuSlots'
import { ROUTES } from './rows'
import { NPU_COLS, NPU_TABS, arrayHolders, arrayOwners, arrayShared, columnsSub, npuStatusParts, type NpuHardware, type NpuOccupancy } from './npu'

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
  const holders = arrayHolders(occ?.slots)
  const owners = arrayOwners(holders)
  const shared = arrayShared(holders)
  const tab = NPU_TABS.find((t) => t.id === sub)?.id ?? 'lanes'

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
      {tab === 'models' ? (
        <NpuModelsPanel xdnaSlots={new Set((occ?.slots ?? []).filter((s) => s.engine === 'xdna').map((s) => s.name))} onOpenSlot={onOpenSlot} onNewSlot={(model) => setDrawer({ open: true, mode: 'create', initialModel: model })} imageMissing={occ?.npu_engines?.xdna?.pulled === false} />
      ) : tab === 'engines' ? (
        <NpuEnginesPanel occ={occ} hw={hw} profiles={profiles} runtimes={runtimes} onProfileAction={onProfileAction} onOpenSlot={onOpenSlot} />
      ) : (
        <>
          {occ?.shared_warning ? <p className="slots-note" role="status">{occ.shared_warning}</p> : null}
          <div className="slots-npu-band" data-testid="npu-array-band">
            <div className="slots-npu-cols" role="img" aria-label={columnsSub(occ)}>
              {Array.from({ length: NPU_COLS }, (_, c) => {
                const owner = owners[c]
                return <span key={c} className={`slots-npu-col${owner ? ` is-${owner.engine}` : ''}`} title={owner ? `column ${c} · ${owner.name}` : `column ${c} · free`} />
              })}
            </div>
            <p className="slots-note">{columnsSub(occ)} · {shared ? 'shared · time-sliced — allocated columns, not per-tile utilisation' : 'allocated columns — not per-tile utilisation'}</p>
          </div>
          <ul className="slots-npu-lanes" data-testid="npu-lanes">
            {holders.length === 0 ? <li className="slots-note">{COPY.tip.npuIdle}</li> : holders.map((h) => (
              <li key={h.name}><b>{h.name}</b> · {h.engine === 'xdna' ? 'ggml-xdna' : 'FLM'} · columns {h.cols.join(', ')}{h.serving ? ' · serving' : ''}</li>
            ))}
          </ul>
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
