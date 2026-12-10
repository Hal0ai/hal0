// The GGML lane (Slots, NPU, Lanes), ported from the 1.9 GgmlLane.jsx (#4628): the ggml-xdna slots
// (llama-server on the NPU), one card each. Start, stop and restart in place; create and edit open the
// slot drawer in the page. Every readout is a real slot field or a dash.
import { useAreaMutation, useAreaQuery } from '../../api/v2'
import { Button, Chip, StateMark, toast } from '../../ui'
import { COPY, say } from './copy'
import { LaneControls } from './LaneControls'
import { laneMark, laneReadout } from './npuLane'
import { ggmlPerOpLine } from './ggmlSlot'
import { isXdna, lanePhase, type NpuSlot } from './npuSlots'
import { ROUTES } from './rows'
import { useNpuStart } from './useNpuStart'
import { XdnaFitChips } from './XdnaFitChips'
import type { NpuHardware, NpuOccupancy } from './npu'

function GgmlCard({ slot, hostPmode, onEdit }: { slot: NpuSlot; hostPmode: string | null; onEdit(slot: NpuSlot): void }) {
  const start = useNpuStart()
  const stop = useAreaMutation<{ name: string }>('POST', (b) => ROUTES.unload(b.name), { invalidate: [['slots'], ['npu-occupancy']] })
  const startOrWarn = (kind: 'load' | 'restart') => start.run(slot.name, kind).catch((e: unknown) => toast(e instanceof Error ? `${slot.name}: ${e.message}` : say(kind === 'load' ? 'loadFailed' : 'restartFailed')))
  const wantsPmode = slot.pmode && hostPmode && slot.pmode !== hostPmode ? slot.pmode : null
  const fitRow = slot.xdnaPath ? { xdna_path: slot.xdnaPath, reason: slot.xdnaReason } : null
  const perOp = ggmlPerOpLine(fitRow)
  const readout = laneReadout(slot)
  return (
    <div className="slots-role" data-testid={`ggml-card-${slot.name}`}>
      <div className="slots-role-head">
        <StateMark {...laneMark(slot)} />
        <b>{slot.name}</b>
        {slot.port ? <span>{`:${slot.port}`}</span> : null}
        <span className="slots-role-gap" />
        <LaneControls slot={slot} onStart={() => void startOrWarn('load')} onStop={() => void stop.run({ name: slot.name }).catch(() => toast(say('unloadFailed')))} onRestart={() => void startOrWarn('restart')} onEdit={() => onEdit(slot)} />
      </div>
      <p className="slots-role-note">{slot.model ?? COPY.label.noModel}</p>
      <div className="slots-npu-row">
        <XdnaFitChips row={fitRow} testid={`ggml-${slot.name}`} />
        <Chip>{slot.profile ?? 'xdna'}</Chip>
        {wantsPmode ? <span data-testid={`ggml-pmode-${slot.name}`}><Chip tone="warn" tip={`${COPY.label.ggHostPmode} ${hostPmode}`}>{`${COPY.label.ggWants} ${wantsPmode}`}</Chip></span> : slot.tuneKnobs > 0 ? <span data-testid={`ggml-knobs-${slot.name}`}><Chip>{`${slot.tuneKnobs} ${slot.tuneKnobs === 1 ? COPY.label.ggKnob : COPY.label.ggKnobMany}`}</Chip></span> : null}
      </div>
      {perOp ? <p className="slots-role-note" data-testid={`ggml-${slot.name}-perop`} title={slot.xdnaReason}>{perOp}</p> : null}
      <p className="slots-role-note" data-testid={`ggml-mx-${slot.name}`}>{lanePhase(slot) === 'up' ? (readout ?? COPY.label.dash) : COPY.label.ggNotRunning}</p>
      {start.dialog}
    </div>
  )
}

export interface GgmlLaneProps {
  slots: readonly NpuSlot[]
  occ?: NpuOccupancy
  hw?: NpuHardware
  onNew(): void
  onEdit(slot: NpuSlot): void
}

export function GgmlLane({ slots, occ, hw, onNew, onEdit }: GgmlLaneProps) {
  const pull = useAreaMutation<{ id: string }>('POST', (b) => ROUTES.runnerImagePull(b.id), { invalidate: [['runner-images'], ['npu-occupancy']] })
  const xdna = slots.filter((s) => isXdna(s))
  const missing = occ?.npu_engines?.xdna?.pulled === false
  return (
    <section className="slots-lane" data-testid="ggml-lane" aria-label={COPY.label.ggLane}>
      <header className="slots-lane-head">
        <h3 className="slots-lane-title">{COPY.label.ggLane} <span>{COPY.label.ggLaneSub}</span></h3>
      </header>
      {missing ? (
        <div className="slots-npu-row" data-testid="ggml-pull-banner">
          <span>{say('npuImageMissing')}</span>
          <Button variant="ghost" pending={pull.pending} onClick={() => void pull.run({ id: 'xdna' }).catch((e: unknown) => toast(e instanceof Error ? e.message : say('installFailed')))}>{COPY.action.pull}</Button>
        </div>
      ) : null}
      {xdna.length === 0 ? (
        <p className="slots-note">{say('npuNoGgml')}</p>
      ) : (
        <div className="slots-roles">
          {xdna.map((s) => <GgmlCard key={s.name} slot={s} hostPmode={hw?.npu_pmode ?? null} onEdit={onEdit} />)}
        </div>
      )}
      <div>
        <Button variant="primary" size="sm" icon="plus" disabled={missing} tip={missing ? say('npuImageMissing') : undefined} onClick={onNew}>{COPY.action.ggAdd}</Button>
      </div>
      <p className="slots-note">{say('npuGgmlFoot')}</p>
    </section>
  )
}
