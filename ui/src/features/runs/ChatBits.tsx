// Small parts of the chat run tree that the approval and merge cards share: the state chip, the agent
// tile and the slot jack.
import { AgentMark } from '../../ui'
import { laneOf } from '../../ui/lane'
import './chat-tree.css'

export type Tone = '' | 'ok' | 'amber' | 'warn' | 'err'

export function Chip({ word, tone, tip }: { word: string; tone: Tone; tip?: string }) {
  return (
    <span className={`rt-chip${tone ? ` rt-chip-${tone}` : ''}`} data-tip={tip} tabIndex={tip ? 0 : undefined}>
      {word}
    </span>
  )
}

/** The agent's tile: a solid square in its lane colour; an agent from outside gets a dashed edge. */
export function AgentTile({ name, outside, tip }: { name: string; outside?: boolean; tip?: string }) {
  return (
    <span className="rt-tile" data-ext={outside ? 'true' : undefined}>
      <AgentMark name={name} tip={tip} variant="tile" />
    </span>
  )
}

/** The slot as a jack: a socket and the slot's name in its lane colour; grey while the slot is not loaded. */
export function SlotJack({ slot, off }: { slot: string; off?: boolean }) {
  return (
    <span className={`rt-jack${off ? ' rt-jack-off' : ''}`} data-lane={laneOf(slot)} data-tip={`hal0/${slot}`} tabIndex={0}>
      <span className="rt-sock" />
      {slot}
    </span>
  )
}


/** The run branch the merge works on: `hal0/run-<id>`, whether or not the id already starts with `run-`. */
export const branchOf = (runId: string): string => `hal0/${runId.startsWith('run-') ? runId : `run-${runId}`}`
