import { laneOf } from './lane'
import './AgentMark.css'

export interface SlotPillProps {
  slot: string
  kind: 'model' | 'utility'
  off?: boolean
}

export function SlotPill({ slot, kind, off }: SlotPillProps) {
  return (
    <span className={`u-slotpill u-slotpill-${kind}${off ? ' u-slotpill-off' : ''}`} data-lane={laneOf(slot)} data-tip={`hal0/${slot}`} tabIndex={0}>
      {slot}
    </span>
  )
}
