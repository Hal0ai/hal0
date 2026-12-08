// The Backends tab: the engine and the device, the build on the box and the one
// the catalogue offers.
import { useState } from 'react'
import { Banner, Button, EmptyState, Field, IconButton, KeyValue, ListGrid, Menu, Modal, SlotPill, StateMark, type Column } from '../../ui'
import { COPY, say } from './copy'
import { backendMark, type BackendRow } from './rows'

export type BackendActionKind = 'update' | 'check' | 'install' | 'apply-update'

export interface BackendAction {
  kind: BackendActionKind
  backend?: BackendRow
}

export interface BackendsTabProps {
  backends: BackendRow[]
  pending: string | null
  onAction(action: BackendAction): void
}

function BackendActions({ row, pending, onAction }: { row: BackendRow; pending: boolean; onAction(action: BackendAction): void }) {
  const items = [
    ...(row.update && row.next ? [{ key: 'update', label: `${COPY.action.update} ${row.next}`, icon: 'update' as const, onSelect: () => onAction({ kind: 'update', backend: row }) }] : []),
    { key: 'check', label: COPY.action.check, icon: 'ok' as const, onSelect: () => onAction({ kind: 'check', backend: row }) },
  ]
  return (
    <span className="slots-acts" onClick={(e) => e.stopPropagation()}>
      {row.busy ? (
        <span className="slots-sp" aria-hidden="true" />
      ) : row.update && row.next ? (
        <IconButton icon="update" label={`${COPY.action.update} ${row.next}`} pending={pending} onClick={() => onAction({ kind: 'update', backend: row })} />
      ) : row.installed ? (
        <IconButton icon="ok" label={COPY.action.check} pending={pending} onClick={() => onAction({ kind: 'check', backend: row })} />
      ) : (
        <IconButton icon="save" label={COPY.action.install} pending={pending} onClick={() => onAction({ kind: 'install', backend: row })} />
      )}
      <Menu label={COPY.action.more} items={items} trigger={<IconButton icon="dots" label={COPY.action.more} pending={pending} />} />
    </span>
  )
}

function backendColumns(pending: string | null, onAction: (action: BackendAction) => void): Column<BackendRow>[] {
  return [
    {
      key: 'state',
      header: '',
      kind: 'mark',
      cell: (r) => {
        const mark = backendMark(r)
        return <StateMark tone={mark.tone} tip={mark.tip} />
      },
      phone: 'line',
    },
    {
      key: 'backend',
      header: COPY.header.backend,
      kind: 'text',
      cell: (r) => (
        <span className="slots-model-stack">
          <b className="slots-be-name">{r.label}</b>
          <span className="slots-model-note">{r.kinds}</span>
        </span>
      ),
      tip: (r) => r.label,
      phone: 'line',
    },
    { key: 'build', header: COPY.header.build, kind: 'text', cell: (r) => (r.installed ? r.build : '–'), tip: (r) => r.build, phone: 1 },
    { key: 'image', header: COPY.header.image, kind: 'text', cell: (r) => (r.installed ? r.image : '–'), tip: (r) => r.image, phone: 2 },
    { key: 'slots', header: COPY.header.slots, kind: 'pill', cell: (r) => r.slots.map((s) => <SlotPill key={s} slot={s} kind="model" />), tip: (r) => r.slots.join(', '), phone: 4 },
    {
      key: 'actions',
      header: '',
      kind: 'actions',
      cell: (r) => <BackendActions row={r} pending={pending === r.id} onAction={onAction} />,
      phone: 5,
    },
  ]
}

/** The update notice: what is on the box, what the catalogue offers and what restarts. */
function UpdateModal({ row, onClose, onAction }: { row: BackendRow; onClose(): void; onAction(action: BackendAction): void }) {
  const [pending, setPending] = useState(false)
  const [error, setError] = useState<string | null>(null)
  return (
    <Modal
      title={COPY.label.updateBackend}
      open
      onClose={onClose}
      footer={
        <>
          <Button variant="ghost" onClick={onClose}>
            {COPY.action.cancel}
          </Button>
          <Button
            variant="primary"
            pending={pending}
            onClick={() => {
              setPending(true)
              setError(null)
              try {
                onAction({ kind: 'apply-update', backend: row })
                onClose()
              } catch (e) {
                setError(e instanceof Error ? e.message : String(e))
              } finally {
                setPending(false)
              }
            }}
          >
            {COPY.action.updateAndRestart}
          </Button>
        </>
      }
    >
      <KeyValue
        rows={[
          { label: COPY.label.now, value: row.build },
          { label: COPY.label.next, value: row.next ?? '–' },
        ]}
      />
      <Field label={COPY.label.restarts}>
        <span className="slots-restarts">{row.slots.length ? row.slots.map((s) => <SlotPill key={s} slot={s} kind="model" />) : '–'}</span>
      </Field>
      {error ? <Banner tone="err" title={error} /> : null}
    </Modal>
  )
}

export function BackendsTab({ backends, pending, onAction }: BackendsTabProps) {
  const [updating, setUpdating] = useState<BackendRow | null>(null)

  const onBackendAction = (action: BackendAction) => {
    if (action.kind === 'update' && action.backend) setUpdating(action.backend)
    else onAction(action)
  }

  return (
    <div className="slots-tab">
      <ListGrid<BackendRow>
        id="backends"
        columns={backendColumns(pending, onBackendAction)}
        groups={[
          { key: 'installed', label: COPY.label.installedGroup, rows: backends.filter((b) => b.installed) },
          { key: 'available', label: COPY.label.availableGroup, rows: backends.filter((b) => !b.installed) },
        ].filter((g) => g.rows.length > 0)}
        rowKey={(r) => r.id}
        empty={<EmptyState title={say('noBackends')} />}
      />
      {updating ? <UpdateModal row={updating} onClose={() => setUpdating(null)} onAction={onBackendAction} /> : null}
    </div>
  )
}
