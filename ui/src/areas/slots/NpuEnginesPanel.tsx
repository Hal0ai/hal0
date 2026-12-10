// The NPU Engines & profiles sub-tab (#4628): what hal0 can and cannot read about the NPU host,
// the two engine images (FLM, ggml-xdna) and the NPU profiles with the slots that use them and a
// Duplicate action (the Profiles tab form). Ported from the 1.9 NpuEnginesPanel.jsx; every
// readout is a real field or a dash.
import { useMemo, useState } from 'react'
import { useQueryClient } from '@tanstack/react-query'
import { apiGet } from '../../api/client'
import { useAreaQuery } from '../../api/v2'
import { Button, Chip, EmptyState, StateMark, Unavailable, copyWithToast, toast } from '../../ui'
import { COPY, say } from './copy'
import type { NpuHardware, NpuOccupancy } from './npu'
import { npuProfiles, readinessRows, type ReadinessState } from './npuPanels'
import { ProfileModal, type ProfileAction } from './ProfilesTab'
import type { ProfileRow } from './rows'
import type { RuntimeOption } from './profileTyped'

export const NPU_ENGINE_ROUTES = { profiles: '/api/profiles', slots: '/api/slots', flmModels: '/api/slots/flm/models' } as const

function ReadyMark({ state }: { state: ReadinessState }) {
  if (state === 'ok') return <StateMark tone="ok" tip={COPY.state.npuReady} />
  if (state === 'warn') return <StateMark tone="warn" tip={COPY.state.npuWarn} />
  if (state === 'info') return <StateMark tone="idle" tip={COPY.state.npuInfo} />
  return <StateMark tone="idle" tip={COPY.state.npuUnknown} />
}

const DASH = '–'
const LOCKED_ENV = 'GGML_XDNA_PGEMM_GLU_A=0'

export interface NpuEnginesPanelProps {
  occ: NpuOccupancy | undefined
  hw: NpuHardware | undefined
  profiles: ProfileRow[]
  runtimes: RuntimeOption[]
  onProfileAction(action: ProfileAction): void
  onOpenSlot(name: string): void
}

export function NpuEnginesPanel({ occ, hw, profiles, runtimes, onProfileAction, onOpenSlot }: NpuEnginesPanelProps) {
  const profQ = useAreaQuery<unknown[]>(['profiles'], NPU_ENGINE_ROUTES.profiles)
  const slotsQ = useAreaQuery<unknown[]>(['slots'], NPU_ENGINE_ROUTES.slots)
  const qc = useQueryClient()
  const [refreshing, setRefreshing] = useState(false)
  const [cloning, setCloning] = useState<ProfileRow | null>(null)
  const rows = useMemo(() => readinessRows(occ?.npu_host, hw), [occ, hw])
  const list = useMemo(
    () => (profQ.status === 'ok' ? npuProfiles(profQ.data, slotsQ.status === 'ok' ? slotsQ.data : []) : []),
    [profQ, slotsQ],
  )
  const flm = occ?.npu_engines?.flm
  const xdna = occ?.npu_engines?.xdna

  const refresh = async () => {
    setRefreshing(true)
    try {
      await apiGet(NPU_ENGINE_ROUTES.flmModels)
      await qc.invalidateQueries({ queryKey: ['flm-models'] })
      toast(say('npuCatalogueDone'))
    } catch {
      toast(say('npuCatalogueFailed'))
    } finally {
      setRefreshing(false)
    }
  }

  return (
    <div className="slots-npu-panels" data-testid="npu-engines">
      <section className="slots-npu-panel" data-testid="npu-readiness" aria-label={COPY.label.npuReadiness}>
        <h3 className="slots-npu-head">{COPY.label.npuReadiness}</h3>
        <p className="slots-note">{COPY.tip.npuReadinessNote}</p>
        {rows.map((r) => (
          <div key={r.id} className="slots-npu-row" data-testid={`ready-${r.id}`} data-state={r.state}>
            {r.state !== 'info' ? <ReadyMark state={r.state} /> : null}
            <span className="slots-npu-name">{r.label}</span>
            <span className="slots-note">{r.detail}</span>
            {r.command ? (
              <span className="slots-npu-cmd">
                <code>{r.command}</code>
                <button type="button" className="slots-npu-fix" data-testid="ready-pmode-copy" onClick={() => void copyWithToast(r.command ?? '')}>{COPY.action.copyCommand}</button>
              </span>
            ) : null}
          </div>
        ))}
      </section>

      <section className="slots-npu-panel" data-testid="npu-engine-flm" aria-label={COPY.label.npuFlmEngine}>
        <h3 className="slots-npu-head">{COPY.label.npuFlmEngine}</h3>
        <div className="slots-npu-row"><span className="slots-npu-name">{COPY.header.image}</span><code data-testid="engine-flm-image">{flm?.image ?? DASH}</code></div>
        <div className="slots-npu-row"><span className="slots-npu-name">{COPY.label.version}</span><code data-testid="engine-flm-version">{flm?.version ?? DASH}</code></div>
        <div className="slots-npu-row">
          <Button variant="ghost" size="sm" icon="refresh" pending={refreshing} onClick={() => void refresh()}>{COPY.action.refreshCatalogue}</Button>
        </div>
      </section>

      <section className="slots-npu-panel" data-testid="npu-engine-xdna" aria-label={COPY.label.npuXdnaEngine}>
        <h3 className="slots-npu-head">{COPY.label.npuXdnaEngine}</h3>
        <div className="slots-npu-row"><span className="slots-npu-name">{COPY.header.image}</span><code data-testid="engine-xdna-image">{xdna?.image ?? DASH}</code></div>
        <div className="slots-npu-row"><span className="slots-npu-name">{COPY.label.tag}</span><code data-testid="engine-xdna-tag">{xdna?.tag ?? DASH}</code></div>
        <div className="slots-npu-row">
          <span className="slots-npu-name">{COPY.label.pulled}</span>
          <code data-testid="engine-xdna-pulled">{xdna?.pulled == null ? COPY.label.unknownWord : xdna.pulled ? COPY.label.yes : COPY.label.no}</code>
        </div>
        <div className="slots-npu-row">
          <span className="slots-npu-name">{COPY.label.locked}</span>
          <span data-testid="engine-xdna-locked"><Chip tip={COPY.tip.engineLocked}>{LOCKED_ENV}</Chip></span>
        </div>
      </section>

      <section className="slots-npu-panel" data-testid="npu-profiles" aria-label={COPY.label.npuProfiles}>
        <h3 className="slots-npu-head">{COPY.label.npuProfiles}</h3>
        {profQ.status === 'unavailable' ? <Unavailable reason={say('npuReadFailed')} retry={profQ.retry} /> : null}
        {profQ.status === 'loading' ? <p className="slots-note" role="status">{say('npuLoading')}</p> : null}
        {profQ.status === 'ok' && list.length === 0 ? <EmptyState title={say('npuNoProfiles')} /> : null}
        {list.map((p) => (
          <div key={p.name} className="slots-npu-row" data-testid={`npu-profile-${p.name}`}>
            <Chip tone={p.engine === 'flm' ? 'accent' : 'mem'}>{p.engine === 'flm' ? 'FLM' : 'ggml-xdna'}</Chip>
            <span className="slots-npu-name">{p.name}{p.seed ? <Chip>{COPY.label.seedMark}</Chip> : null}</span>
            <span className="slots-note">{p.body}</span>
            <span className="slots-note" data-testid={`npu-profile-${p.name}-usedby`}>
              {p.usedBy.length === 0 ? COPY.label.unusedSlots : p.usedBy.map((n) => (
                <button key={n} type="button" className="slots-npu-used" data-testid={`npu-used-${n}`} onClick={() => onOpenSlot(n)}>{n}</button>
              ))}
            </span>
            <Button variant="ghost" size="sm" icon="copy" onClick={() => setCloning(profiles.find((x) => x.name === p.name) ?? null)}>{COPY.action.duplicate}</Button>
          </div>
        ))}
      </section>

      {cloning ? <ProfileModal form={{ kind: 'clone', profile: cloning }} profiles={profiles} runtimes={runtimes} onClose={() => setCloning(null)} onAction={onProfileAction} /> : null}
    </div>
  )
}
