import { useState } from 'react'
import { useInstalls, usePluginHealth, useRevokeInstall, useRotateInstall, type KeyOnce } from '../../api/v2/agents'
import type { Agent, Install } from '../../api/v2/types'
import { Button, Chip, ConfirmModal, EmptyState, Icon, ListGrid, Modal, StateMark, Unavailable, relTime, type Column } from '../../ui'
import { AddInstallModal } from './AddInstallModal'
import { degradedPiece } from './AgentCard'
import { COPY, fill } from './copy'
import { KeyShown, useDropKeyResults } from './KeyShown'
import './agents.css'

const STALE_MS = 90 * 24 * 3600 * 1000

function tone(i: Install, now: number): 'ok' | 'warn' | 'err' {
  if (i.revoked_at) return 'err'
  if (i.last_seen && now - Date.parse(i.last_seen) > STALE_MS) return 'warn'
  return 'ok'
}

const VIA_LABEL = { plugin: COPY.label.viaPlugin, signin: COPY.label.viaSignin, key: COPY.label.viaKey }
const VIA_TIP = { plugin: COPY.tip.viaPlugin, signin: COPY.tip.viaSignin, key: COPY.tip.viaKey }

/** The installs of one agent: one row each, state first, the key's fingerprint only in a tip. */
export function Installs({ agent, baseUrl }: { agent: Agent; baseUrl: string }) {
  const installs = useInstalls(agent.name)
  const revoke = useRevokeInstall(agent.name)
  const rotate = useRotateInstall(agent.name)
  const dropKeyResults = useDropKeyResults()
  const [revoking, setRevoking] = useState<Install | null>(null)
  const [rotating, setRotating] = useState<Install | null>(null)
  const [shown, setShown] = useState<KeyOnce | null>(null)
  const [adding, setAdding] = useState(false)
  const [memoryFor, setMemoryFor] = useState<Install | null>(null)
  const [error, setError] = useState<string | null>(null)
  const health = usePluginHealth(agent.name)
  const now = Date.now()

  if (installs.status === 'unavailable') return <Unavailable reason={installs.reason} retry={installs.retry} />
  if (installs.status === 'loading') return <EmptyState title={String(COPY.text.loading)} />

  const columns: Column<Install>[] = [
    {
      key: 'state',
      header: '',
      kind: 'mark',
      phone: 'line',
      cell: (i) => {
        if (i.id === 'plugin') {
          if (health.status !== 'ok') return <StateMark tone="idle" tip={COPY.state.noReport} />
          return piece ? <StateMark tone="warn" tip={fill(String(COPY.tip.degraded), { piece })} /> : <StateMark tone="ok" tip={COPY.state.active} />
        }
        const t = tone(i, now)
        if (t === 'err') return <StateMark tone={t} tip={COPY.state.revoked} />
        if (t === 'warn') return <StateMark tone={t} tip={COPY.state.stale} />
        return <StateMark tone={t} tip={COPY.state.active} />
      },
    },
    {
      key: 'name',
      header: '',
      kind: 'text',
      phone: 'line',
      cell: (i) => (
        <span data-tip={i.id === 'plugin' ? COPY.tip.viaPlugin : fill(COPY.tip.installKey, { fp: i.fingerprint, id: i.id })} tabIndex={0}>
          {i.label}
        </span>
      ),
      tip: (i) => i.label,
    },
    {
      key: 'via',
      header: COPY.label.via,
      kind: 'pill',
      phone: 'drop',
      cell: (i) => (
        <Chip tone={i.via === 'key' ? 'warn' : undefined} tip={VIA_TIP[i.via]}>
          {VIA_LABEL[i.via]}
        </Chip>
      ),
    },
    {
      key: 'memory',
      header: '',
      kind: 'pill',
      phone: 2,
      cell: (i) =>
        i.memory_mode === 'hooks' ? (
          <Chip tone="mem" tip={COPY.tip.memoryAuto}>
            {COPY.label.auto}
          </Chip>
        ) : (
          <Chip tip={COPY.tip.memoryTools}>{COPY.label.memoryTools}</Chip>
        ),
    },
    {
      key: 'modelkey',
      header: '',
      kind: 'mark',
      phone: 'drop',
      cell: (i) =>
        i.has_model_key ? (
          <span role="img" aria-label={COPY.label.key} data-tip={COPY.tip.modelKey} tabIndex={0}>
            <Icon name="key" />
          </span>
        ) : null,
    },
    {
      key: 'seen',
      header: COPY.label.seen,
      kind: 'num',
      phone: 1,
      cell: (i) => (
        <span data-tip={i.revoked_at ? COPY.tip.installRevokedSeen : fill(COPY.tip.installSeen, { seen: i.last_seen ?? COPY.label.none })}>
          {i.last_seen ? relTime(i.last_seen, new Date(now)) : COPY.label.none}
        </span>
      ),
    },
    {
      key: 'actions',
      header: '',
      kind: 'actions',
      phone: 'line',
      cell: (i) => {
        if (i.via === 'plugin') return null
        if (i.revoked_at) {
          return (
            <Button variant="ghost" size="sm" onClick={() => setAdding(true)}>
              {COPY.action.signInAgain}
            </Button>
          )
        }
        return (
          <>
            {i.memory_mode === 'tools-only' ? (
              <Button variant="ghost" size="sm" onClick={() => setMemoryFor(i)}>
                {COPY.action.turnOn}
              </Button>
            ) : null}
            <Button
              variant="ghost"
              size="sm"
              pending={rotate.pending}
              onClick={() => setRotating(i)}
            >
              {COPY.action.rotate}
            </Button>
            <Button variant="danger" size="sm" onClick={() => setRevoking(i)}>
              {COPY.action.revoke}
            </Button>
          </>
        )
      },
    },
  ]

  const real = installs.data
  const piece = health.status === 'ok' ? degradedPiece(health.data) : null
  // This box's own plugin is a read-only row built from the plugin health, unless the box already lists one.
  const boxRow: Install | null =
    agent.kind === 'hermes-profile' && !real.some((i) => i.via === 'plugin')
      ? {
          id: 'plugin', agent: agent.name, label: String(COPY.label.thisBox), created_at: '', last_seen: null, revoked_at: null,
          memory_mode: 'hooks', via: 'plugin', has_model_key: false, fingerprint: '', headless: false,
        }
      : null
  const rows = boxRow ? [boxRow, ...real] : real
  return (
    <section className="agents-installs">
      <header className="agents-installs-head">
        <h2 className="agents-section-title">{COPY.header.installs}</h2>
        {agent.kind === 'hermes-profile' ? null : (
          <Button variant="ghost" size="sm" icon="plus" onClick={() => setAdding(true)}>
            {COPY.action.add}
          </Button>
        )}
      </header>
      {error ? <p className="agents-error" role="alert">{error}</p> : null}
      <ListGrid<Install>
        id="installs"
        columns={columns}
        groups={[{ key: 'all', rows }]}
        rowKey={(i) => i.id}
        empty={<EmptyState title={String(COPY.text.noInstalls)} />}
      />
      <ConfirmModal
        title={revoking ? fill(COPY.tip.revokeInstall, { label: revoking.label }) : ''}
        open={revoking !== null}
        onClose={() => setRevoking(null)}
        confirmLabel={COPY.action.revoke}
        cancelLabel={COPY.action.cancel}
        onConfirm={async () => {
          if (!revoking) return
          await revoke.run({ id: revoking.id })
          setRevoking(null)
        }}
      >
        <p>{String(COPY.text.revokeBody)}</p>
      </ConfirmModal>
      <ConfirmModal
        title={rotating ? fill(COPY.tip.rotateConfirm, { label: rotating.label }) : ''}
        open={rotating !== null}
        onClose={() => setRotating(null)}
        confirmLabel={COPY.action.rotateKey}
        cancelLabel={COPY.action.cancel}
        onConfirm={async () => {
          if (!rotating) return
          const id = rotating.id
          setError(null)
          setRotating(null)
          rotate.run({ id }).then((k) => { dropKeyResults(); setShown(k) }, (e: Error) => setError(e.message))
        }}
      >
        <p>{String(COPY.text.rotateBody)}</p>
        <p>{String(COPY.text.rotateNote)}</p>
      </ConfirmModal>
      <Modal title={COPY.tip.rotated} open={shown !== null} onClose={() => setShown(null)}>
        {shown ? <KeyShown value={shown.key} warning={shown.warning} /> : null}
        <div className="agents-modal-actions">
          <Button variant="primary" onClick={() => setShown(null)}>
            {COPY.action.done}
          </Button>
        </div>
      </Modal>
      <AddInstallModal agent={agent} open={adding} onClose={() => setAdding(false)} baseUrl={baseUrl} />
      <AddInstallModal agent={agent} install={memoryFor} open={memoryFor !== null} onClose={() => setMemoryFor(null)} baseUrl={baseUrl} />
    </section>
  )
}
