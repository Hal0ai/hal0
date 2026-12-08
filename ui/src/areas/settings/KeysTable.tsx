import { useMemo, useState, type ReactNode } from 'react'
import { useQueries } from '@tanstack/react-query'
import { V2, useAreaMutation, useAreaQuery } from '../../api/v2'
import type { Agent, Grants, Install } from '../../api/v2/types'
import { AgentMark, Banner, Button, Chip, ConfirmModal, CopyButton, EmptyState, IconButton, ListGrid, Modal, StateMark, type Column } from '../../ui'
import { relTime } from '../../ui'
import { COPY, text } from './copy'
import { request } from './request'

export interface KeyRow {
  install: Install
  agent: Agent | undefined
}

/** Ninety days without a use. */
const UNUSED_DAYS = 90
const UNUSED_MS = UNUSED_DAYS * 24 * 60 * 60 * 1000

const installsOf = (body: unknown): Install[] => {
  if (Array.isArray(body)) return body as Install[]
  const list = (body as { installs?: unknown } | null)?.installs
  return Array.isArray(list) ? (list as Install[]) : []
}

const grantsOf = (agent: Agent | undefined): Grants | undefined => agent?.grants

export interface KeysTableProps {
  /** The reference time for "last used"; the tests pass a fixed one. */
  now?: Date
}

/**
 * Every key in one table, one row per install. A key is shown once when it is made and
 * never again; the fingerprint lives in a tip.
 */
export function KeysTable({ now = new Date() }: KeysTableProps) {
  const agents = useAreaQuery<Agent[]>(['settings', 'agents'], V2.agents)
  const names = useMemo(() => (agents.status === 'ok' ? agents.data.map((a) => a.name) : []), [agents])
  const installs = useQueries({
    queries: names.map((name) => ({
      queryKey: ['settings', 'installs', name],
      queryFn: () => request(V2.installs(name)),
    })),
  })

  const [revoking, setRevoking] = useState<KeyRow | null>(null)
  const [shown, setShown] = useState<{ key: string; label: string } | null>(null)
  const [error, setError] = useState<string | null>(null)

  const revoke = useAreaMutation<{ id: string }, Install>('POST', (b) => V2.installRevoke(b.id), {
    invalidate: [['settings', 'installs'], ['agents']],
  })
  const rotate = useAreaMutation<{ id: string }, { key?: string }>('POST', (b) => V2.installRotate(b.id), {
    invalidate: [['settings', 'installs'], ['agents']],
  })

  const runRotate = async (r: KeyRow) => {
    setError(null)
    try {
      const out = await rotate.run({ id: r.install.id })
      setShown({ key: out.key ?? '', label: r.install.label })
    } catch (e) {
      setError(e instanceof Error && e.message ? e.message : text('failed'))
    }
  }

  const rows: KeyRow[] = useMemo(() => {
    const byName = new Map((agents.status === 'ok' ? agents.data : []).map((a) => [a.name, a]))
    const out: KeyRow[] = []
    installs.forEach((q, i) => {
      const name = names[i]
      for (const install of installsOf(q.data)) out.push({ install, agent: byName.get(name) })
    })
    return out
  }, [agents, installs, names])

  const lastSeen = (r: KeyRow): number | null => {
    const t = Date.parse(r.install.last_seen ?? '')
    return Number.isFinite(t) ? t : null
  }
  const unused = (r: KeyRow): boolean => {
    const t = lastSeen(r)
    return t === null || now.getTime() - t > UNUSED_MS
  }
  const neverSeen = (r: KeyRow): boolean => lastSeen(r) === null

  const stateMark = (r: KeyRow): ReactNode => {
    if (r.install.revoked_at) return <StateMark tone="err" tip={COPY.state.revoked} />
    if (neverSeen(r)) return <StateMark tone="warn" tip={COPY.state.neverUsed} />
    if (unused(r)) return <StateMark tone="warn" tip={COPY.state.unused} />
    return <StateMark tone="ok" tip={COPY.state.ok} />
  }

  const reach = (r: KeyRow): { key: string; label: string }[] => {
    const g = grantsOf(r.agent)
    if (!g) return []
    const out: { key: string; label: string }[] = []
    if (g.slots.length > 0) out.push({ key: 'slots', label: COPY.label.reachSlots })
    if (g.private_read || g.shared !== 'none') out.push({ key: 'memory', label: COPY.label.reachMemory })
    if (g.tools.length > 0) out.push({ key: 'tools', label: COPY.label.reachTools })
    return out
  }

  const columns: Column<KeyRow>[] = [
    {
      key: 'holder',
      header: COPY.header.holder,
      kind: 'mark',
      cell: (r) => <AgentMark name={r.install.agent} tip={r.install.agent} />,
      tip: (r) => r.install.agent,
      phone: 'line',
    },
    {
      key: 'install',
      header: COPY.header.name,
      kind: 'text',
      cell: (r) => (
        <span className="se-keyname">
          <b>{r.install.label || r.install.id}</b>
          <span>{r.install.agent}</span>
        </span>
      ),
      tip: (r) => (r.install.fingerprint ? `${COPY.tip.installFingerprint} ${r.install.fingerprint}` : r.install.id),
      phone: 1,
    },
    {
      key: 'reach',
      header: COPY.header.reach,
      kind: 'chips',
      cell: (r) => reach(r).map((c) => <Chip key={c.key}>{c.label}</Chip>),
      tip: (r) => reach(r).map((c) => c.label).join(', '),
      phone: 'drop',
    },
    {
      key: 'used',
      header: COPY.header.used,
      kind: 'num',
      cell: (r) => relTime(r.install.last_seen ?? '', now),
      phone: 3,
    },
    { key: 'state', header: COPY.header.state, kind: 'text', cell: stateMark, phone: 'drop' },
    {
      key: 'actions',
      header: '',
      kind: 'actions',
      cell: (r) =>
        r.install.revoked_at ? (
          <IconButton icon="ok" label={COPY.action.restore} onClick={() => void runRotate(r)} />
        ) : (
          <>
            <IconButton icon="key" label={COPY.action.rotate} onClick={() => void runRotate(r)} />
            <IconButton icon="trash" label={COPY.action.revoke} onClick={() => setRevoking(r)} />
          </>
        ),
      tip: (r) => r.install.label || r.install.id,
      phone: 'drop',
    },
  ]

  return (
    <>
      {error ? <Banner tone="err" title={error} /> : null}
      <ListGrid
        id="keys"
        columns={columns}
        groups={[{ key: 'keys', rows }]}
        rowKey={(r) => r.install.id}
        empty={<EmptyState title={text('noKeys')} />}
      />
      <ConfirmModal
        title={COPY.action.revoke}
        open={revoking !== null}
        onClose={() => setRevoking(null)}
        onConfirm={async () => {
          if (!revoking) return
          await revoke.run({ id: revoking.install.id })
          setRevoking(null)
        }}
        confirmLabel={COPY.action.revoke}
      >
        <p>{text('revokeKey')}</p>
      </ConfirmModal>
      <Modal
        title={text('newKey')}
        open={shown !== null}
        onClose={() => setShown(null)}
        footer={
          <Button variant="primary" onClick={() => setShown(null)}>
            {COPY.action.close}
          </Button>
        }
      >
        <p>{text('keyShownOnce')}</p>
        <code className="se-key">{shown?.key ?? ''}</code>
        <CopyButton value={shown?.key ?? ''} label={COPY.action.copy} />
      </Modal>
    </>
  )
}
