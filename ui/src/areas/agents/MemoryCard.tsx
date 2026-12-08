import type { ReactNode } from 'react'
import { privateBank, SHARED_BANK, useBanks } from '../../api/v2/memory'
import type { Grants } from '../../api/v2/types'
import { toHash } from '../../app/route'
import { Icon, Switch } from '../../ui'
import { COPY, fill } from './copy'
import './agents.css'

export interface MemoryCardProps {
  agent: string
  grants: Grants
  onChange(next: Grants): void
}

interface BankLine {
  key: string
  icon: 'bank' | 'lock'
  bank: string
  label: string
  count: number | null
  switches: ReactNode
}

/** The memory grants as a card: the shared bank and this agent's private bank, a read and a write switch each. */
export function MemoryCard({ agent, grants, onChange }: MemoryCardProps) {
  const banks = useBanks()
  const countOf = (id: string): number | null => {
    if (banks.status !== 'ok') return null
    // A box still on the 1.x layout has one private bank, hal0:private, instead of one per agent.
    const row = banks.data.find((b) => b.id === id) ?? (id.startsWith('hal0:agent:') ? banks.data.find((b) => b.id === 'hal0:private') : undefined)
    return row ? row.memories : null
  }

  const sharedOn = grants.shared !== 'none'
  const rw = (r: ReactNode, w: ReactNode) => (
    <span className="agents-rw">
      {r}
      {w}
    </span>
  )
  const part = (short: string, sw: ReactNode) => (
    <label className="agents-rw-part">
      <span>{short}</span>
      {sw}
    </label>
  )

  const lines: BankLine[] = [
    {
      key: 'shared',
      icon: 'bank',
      bank: SHARED_BANK,
      label: String(COPY.label.sharedBank),
      count: countOf(SHARED_BANK),
      switches: rw(
        part(
          String(COPY.label.readShort),
          <Switch
            checked={sharedOn}
            label={fill(COPY.tip.sharedRead, { agent })}
            onChange={(v) => onChange({ ...grants, shared: v ? 'read' : 'none' })}
          />,
        ),
        part(
          String(COPY.label.writeShort),
          <Switch
            checked={grants.shared === 'write'}
            label={fill(COPY.tip.sharedWrite, { agent })}
            onChange={(v) => onChange({ ...grants, shared: v ? 'write' : 'read' })}
          />,
        ),
      ),
    },
    {
      key: 'private',
      icon: 'lock',
      bank: privateBank(agent),
      label: String(COPY.label.privateBank),
      count: countOf(privateBank(agent)),
      switches: rw(
        part(
          String(COPY.label.readShort),
          <Switch
            checked={grants.private_read}
            label={COPY.tip.privateRead}
            onChange={(v) => onChange({ ...grants, private_read: v })}
          />,
        ),
        part(
          String(COPY.label.writeShort),
          <Switch
            checked={grants.private_write}
            label={COPY.tip.privateWrite}
            onChange={(v) => onChange({ ...grants, private_write: v })}
          />,
        ),
      ),
    },
  ]

  return (
    <div className="agents-card agents-bankcard">
      {lines.map((l) => {
        const count = l.count === null ? String(COPY.text.countUnknown) : fill(String(COPY.text.memoriesCount), { count: l.count })
        return (
          <div key={l.key} className="agents-bankrow" data-bank={l.key}>
            <span className="agents-tile agents-bankicon">
              <Icon name={l.icon} />
            </span>
            <span className="agents-reach-name">
              <a
                className="agents-banklink"
                href={toHash({ area: 'memory', tab: 'memories', params: { bank: l.bank } })}
                data-tip={fill(COPY.tip.openBank, { bank: l.label })}
              >
                {l.label}
              </a>
              <span className="agents-reach-sub" data-tip={fill(COPY.tip.bankCount, { count, bank: l.label })} tabIndex={0}>
                {count}
              </span>
            </span>
            {l.switches}
          </div>
        )
      })}
    </div>
  )
}
