// The NPU tab (#4628), Lanes panel: the status line, the array band (which AIE columns each lane holds)
// and one row per lane. Read-only: the FLM and GGML lane controls, the Models panel and the
// Engines & profiles panel are not here yet.
import { useAreaQuery } from '../../api/v2'
import { EmptyState } from '../../ui'
import { NPU_COLS, NPU_TABS, arrayHolders, arrayOwners, arrayShared, columnsSub, npuStatusParts, type NpuHardware, type NpuOccupancy } from './npu'

export const NPU_ROUTES = { occupancy: '/api/npu/occupancy', hardware: '/api/stats/hardware' } as const

export function NpuTab({ sub }: { sub?: string }) {
  const occQ = useAreaQuery<NpuOccupancy>(['npu-occupancy'], NPU_ROUTES.occupancy)
  const hwQ = useAreaQuery<NpuHardware>(['npu-hardware'], NPU_ROUTES.hardware)
  const occ = occQ.status === 'ok' ? occQ.data : undefined
  const hw = hwQ.status === 'ok' ? hwQ.data : undefined
  const holders = arrayHolders(occ?.slots)
  const owners = arrayOwners(holders)
  const shared = arrayShared(holders)
  const tab = NPU_TABS.find((t) => t.id === sub)?.id ?? 'lanes'

  if (occQ.status === 'ok' && occ && !occ.present && (occ.slots ?? []).length === 0) {
    return <EmptyState title="No NPU on this box: hal0 found no AMD XDNA NPU and no NPU slot is configured." />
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
      {tab !== 'lanes' ? (
        <EmptyState title={`${NPU_TABS.find((t) => t.id === tab)?.label ?? ''}: not in this build yet. Use the Lanes view.`} />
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
            {holders.length === 0 ? <li className="slots-note">Nothing holds the NPU.</li> : holders.map((h) => (
              <li key={h.name}><b>{h.name}</b> · {h.engine === 'xdna' ? 'ggml-xdna' : 'FLM'} · columns {h.cols.join(', ')}{h.serving ? ' · serving' : ''}</li>
            ))}
          </ul>
        </>
      )}
    </div>
  )
}
