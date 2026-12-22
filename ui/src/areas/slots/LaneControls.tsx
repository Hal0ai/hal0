// The start, stop and restart controls of a lane card (#4628), ported from the 1.9 SlotControls.
import { toSlotLog } from '../../app/links'
import { toHash } from '../../app/route'
import { IconButton } from '../../ui'
import { COPY } from './copy'
import { lanePhase, type NpuSlot } from './npuSlots'

export interface LaneControlsProps {
  slot: Pick<NpuSlot, 'name' | 'status'>
  onStart(): void
  onStop(): void
  onRestart(): void
  onEdit(): void
}

export function LaneControls({ slot, onStart, onStop, onRestart, onEdit }: LaneControlsProps) {
  const phase = lanePhase(slot)
  return (
    <span className="slots-lane-ctl">
      {phase === 'off' ? <IconButton icon="play" framed="ok" label={COPY.action.load} onClick={onStart} /> : null}
      {phase !== 'off' ? <IconButton icon="stop" label={COPY.action.unload} onClick={onStop} /> : null}
      {phase === 'up' ? <IconButton icon="refresh" label={COPY.action.restart} onClick={onRestart} /> : null}
      <IconButton icon="file" label={COPY.action.logs} onClick={() => { window.location.hash = toHash(toSlotLog(slot.name)) }} />
      <IconButton icon="edit" label={COPY.action.edit} onClick={onEdit} />
    </span>
  )
}
