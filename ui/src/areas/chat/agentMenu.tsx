// The rows of the "Talk to" menu, shared by the header's switcher and the composer's: a monogram,
// the name over its slot and state, a tag when its slot is not loaded, a tick on the one in use,
// and a way through to the Agents page.
import type { ReactNode } from 'react'
import type { Agent, SlotLike } from '../../api/v2/types'
import { toHash } from '../../app/route'
import { AgentMark, Chip, Icon } from '../../ui'
import { slotLoaded } from './agentInfo'
import { COPY, TEXT } from './copy'
import { PTEXT } from './popoverCopy'

export interface AgentMenuRow {
  key: string
  label: string
  sub: string
  lead: ReactNode
  trail?: ReactNode
  checked?: boolean
  rule?: boolean
  icon?: 'agents'
  onSelect: () => void
}

export function agentMenuItems(agents: Agent[], slots: SlotLike[], current: string, onPick: (name: string) => void): AgentMenuRow[] {
  const rows: AgentMenuRow[] = agents.map((a) => {
    const s = slots.find((x) => x.name === a.grants.default_slot)
    const hermes = a.kind === 'hermes-profile'
    const state = !hermes ? PTEXT.reachesBox : slotLoaded(s) ? TEXT.loaded : TEXT.notLoaded
    return {
      key: a.name,
      label: a.name,
      sub: hermes ? `${COPY.label.slotWord} ${a.grants.default_slot} · ${state}` : `${PTEXT.external} · ${state}`,
      lead: <AgentMark name={a.name} />,
      trail: hermes && !slotLoaded(s) ? <Chip tone="warn">{PTEXT.unloaded}</Chip> : undefined,
      checked: a.name === current,
      onSelect: () => onPick(a.name),
    }
  })
  rows.push({
    key: '+manage',
    label: PTEXT.manage,
    sub: PTEXT.manageSub,
    lead: <Icon name="agents" />,
    rule: true,
    onSelect: () => {
      window.location.hash = toHash({ area: 'agents', params: {} })
    },
  })
  return rows
}
