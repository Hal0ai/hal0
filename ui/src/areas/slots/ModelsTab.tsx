// The Models tab: what is on the box, what can be pulled and where a slot can point.
import { useState } from 'react'
import { Banner, bytes, Button, Chip, EmptyState, Field, Icon, IconButton, ListGrid, Menu, Meter, Modal, Segmented, Select, SlotPill, StateMark, TextInput, type Column } from '../../ui'
import { COPY, say } from './copy'
import { catalogFit, ctxLabel, modelMark, type ModelRow, type ProviderRow, type PullRow } from './rows'

export type ModelActionKind = 'pull' | 'cancel' | 'delete' | 'update' | 'put' | 'update-all' | 'add-repo' | 'add-file' | 'test' | 'remove'

export interface ModelAction {
  kind: ModelActionKind
  model?: ModelRow
  pull?: PullRow
  provider?: ProviderRow
  id?: string
  path?: string
  repo?: string
}

export interface ModelsTabProps {
  box: ModelRow[]
  catalog: ModelRow[]
  pulls: PullRow[]
  providers: ProviderRow[]
  freeBytes: number
  pending: string | null
  onAction(action: ModelAction): void
  /** The pullable files of a model repository. */
  onInspect(repo: string): Promise<{ id: string; name: string; bytes: number | null }[]>
}

type View = 'box' | 'catalog' | 'providers'

/** The icon of a model row, and the menu that holds the same actions. */
function ModelActions({ row, pending, onAction }: { row: ModelRow; pending: boolean; onAction(action: ModelAction): void }) {
  const inSlot = row.slots.length > 0
  const reason = inSlot ? `${COPY.tip.inSlot} ${row.slots.join(', ')}` : undefined
  return (
    <span className="slots-acts" onClick={(e) => e.stopPropagation()}>
      <IconButton icon="put" label={COPY.action.put} pending={pending} onClick={() => onAction({ kind: 'put', model: row })} />
      {row.update ? (
        <IconButton icon="update" label={COPY.action.update} pending={pending} onClick={() => onAction({ kind: 'update', model: row })} />
      ) : (
        <span className="slots-sp" aria-hidden="true" />
      )}
      <IconButton icon="trash" label={COPY.action.delete} pending={pending} disabledReason={reason} onClick={() => onAction({ kind: 'delete', model: row })} />
      <Menu
        label={COPY.action.more}
        items={[
          { key: 'put', label: COPY.action.put, icon: 'put', onSelect: () => onAction({ kind: 'put', model: row }) },
          ...(row.update ? [{ key: 'update', label: COPY.action.update, icon: 'update' as const, onSelect: () => onAction({ kind: 'update', model: row }) }] : []),
          { key: 'delete', label: COPY.action.delete, icon: 'trash', danger: true, disabled: inSlot, tip: reason, onSelect: () => onAction({ kind: 'delete', model: row }) },
        ]}
        trigger={<IconButton icon="dots" label={COPY.action.more} pending={pending} />}
      />
    </span>
  )
}

/** The icon of a catalog row: pull it, or say why it cannot be pulled. */
function CatalogActions({ row, pending, freeBytes, onAction }: { row: ModelRow; pending: boolean; freeBytes: number; onAction(action: ModelAction): void }) {
  const fit = catalogFit(row, freeBytes)
  const reason = fit.tone === 'err' ? COPY.tip.tooBig : undefined
  const done = row.onBox || row.pull !== null
  return (
    <span className="slots-acts" onClick={(e) => e.stopPropagation()}>
      {done ? (
        <span className="slots-sp" aria-hidden="true" />
      ) : (
        <IconButton icon="save" label={COPY.action.pull} pending={pending} disabledReason={reason} onClick={() => onAction({ kind: 'pull', model: row })} />
      )}
    </span>
  )
}

/** The icon of a download: cancel it, or pull it again when it failed. */
function PullActions({ pull, pending, onAction }: { pull: PullRow; pending: boolean; onAction(action: ModelAction): void }) {
  return (
    <span className="slots-acts" onClick={(e) => e.stopPropagation()}>
      {pull.state === 'failed' ? (
        <IconButton icon="save" label={COPY.action.pull} pending={pending} onClick={() => onAction({ kind: 'pull', pull })} />
      ) : (
        <IconButton icon="x" label={COPY.action.cancel} pending={pending} onClick={() => onAction({ kind: 'cancel', pull })} />
      )}
    </span>
  )
}

function modelCell(row: ModelRow) {
  return (
    <span className="slots-model">
      <span className="slots-model-name">{row.name}</span>
      {row.update ? <Chip tone="warn" tip={COPY.tip.updateChip}>{COPY.state.updateReady}</Chip> : null}
      {row.vision ? (
        <span className="slots-eye" data-tip={COPY.tip.vision}>
          <Icon name="eye" />
        </span>
      ) : null}
    </span>
  )
}

function boxColumns(pending: string | null, onAction: (action: ModelAction) => void, freeBytes: number): Column<ModelRow>[] {
  return [
    {
      key: 'state',
      header: '',
      kind: 'mark',
      cell: (r) => {
        const mark = modelMark(r, freeBytes)
        return <StateMark tone={mark.tone} tip={mark.tip} />
      },
      phone: 'line',
    },
    { key: 'model', header: COPY.header.model, kind: 'text', cell: (r) => modelCell(r), tip: (r) => r.name, phone: 'line' },
    { key: 'size', header: COPY.header.size, kind: 'num', cell: (r) => (r.bytes === null ? '–' : bytes(r.bytes)), tip: (r) => (r.bytes === null ? '–' : bytes(r.bytes)), phone: 1 },
    { key: 'ctx', header: COPY.header.ctx, kind: 'num', cell: (r) => ctxLabel(r.ctx), tip: (r) => ctxLabel(r.ctx), phone: 2 },
    { key: 'slots', header: COPY.header.slots, kind: 'pill', cell: (r) => r.slots.map((s) => <SlotPill key={s} slot={s} kind="model" />), tip: (r) => r.slots.join(', '), phone: 3 },
    {
      key: 'actions',
      header: '',
      kind: 'actions',
      cell: (r) => <ModelActions row={r} pending={pending === r.id} onAction={onAction} />,
      phone: 4,
    },
  ]
}

function catalogColumns(pending: string | null, onAction: (action: ModelAction) => void, freeBytes: number): Column<ModelRow>[] {
  const base = boxColumns(pending, onAction, freeBytes)
  return base.map((c) =>
    c.key === 'slots'
      ? {
          ...c,
          cell: (r: ModelRow) => (r.pull ? <span className="slots-pct">{r.pull.percent}%</span> : null),
          tip: (r: ModelRow) => (r.pull ? `${r.pull.percent}%` : ''),
        }
      : c.key === 'actions'
        ? { ...c, cell: (r: ModelRow) => <CatalogActions row={r} pending={pending === r.id} freeBytes={freeBytes} onAction={onAction} /> }
        : c,
  )
}

function pullColumns(pending: string | null, onAction: (action: ModelAction) => void): Column<PullRow>[] {
  return [
    { key: 'state', header: '', kind: 'mark', cell: (r) => <StateMark tone={r.state === 'failed' ? 'err' : r.state === 'paused' ? 'idle' : 'live'} tip={r.state === 'failed' ? r.reason ?? COPY.state.failed : r.state === 'paused' ? COPY.state.paused : COPY.state.downloading} />, phone: 'line' },
    { key: 'model', header: COPY.header.model, kind: 'text', cell: (r) => r.name, tip: (r) => r.name, phone: 'line' },
    { key: 'size', header: COPY.header.size, kind: 'num', cell: (r) => (r.bytes === null ? '–' : bytes(r.bytes)), tip: (r) => (r.bytes === null ? '–' : bytes(r.bytes)), phone: 1 },
    { key: 'ctx', header: COPY.header.ctx, kind: 'num', cell: (r) => ctxLabel(r.ctx), tip: (r) => ctxLabel(r.ctx), phone: 2 },
    {
      key: 'progress',
      header: COPY.header.percent,
      kind: 'num',
      cell: (r) => (
        <span className="slots-progress">
          <Meter parts={[{ key: 'done', value: r.percent, tone: r.state === 'failed' ? 'err' : 'live', tip: `${r.percent}%` }]} total={100} />
          <span className="slots-pct">{r.percent}%</span>
        </span>
      ),
      tip: (r) => `${r.percent}%`,
      phone: 3,
    },
    {
      key: 'actions',
      header: '',
      kind: 'actions',
      cell: (r) => <PullActions pull={r} pending={pending === r.id} onAction={onAction} />,
      phone: 4,
    },
  ]
}

function providerColumns(pending: string | null, onAction: (action: ModelAction) => void): Column<ProviderRow['models'][number]>[] {
  return [
    { key: 'state', header: '', kind: 'mark', cell: () => <StateMark tone="idle" tip={COPY.state.noSlot} />, phone: 'line' },
    { key: 'model', header: COPY.header.model, kind: 'text', cell: (r) => r.name, tip: (r) => r.name, phone: 'line' },
    { key: 'size', header: COPY.header.size, kind: 'num', cell: (r) => (r.bytes === null ? '–' : bytes(r.bytes)), tip: (r) => (r.bytes === null ? '–' : bytes(r.bytes)), phone: 1 },
    { key: 'ctx', header: COPY.header.ctx, kind: 'num', cell: (r) => ctxLabel(r.ctx), tip: (r) => ctxLabel(r.ctx), phone: 2 },
    { key: 'slots', header: COPY.header.slots, kind: 'pill', cell: () => null, tip: () => '', phone: 3 },
    {
      key: 'actions',
      header: '',
      kind: 'actions',
      cell: (r) => (
        <span className="slots-acts" onClick={(e) => e.stopPropagation()}>
          <IconButton icon="put" label={COPY.action.put} pending={pending === r.id} onClick={() => onAction({ kind: 'put' })} />
        </span>
      ),
      phone: 4,
    },
  ]
}

export function ModelsTab({ box, catalog, pulls, providers, freeBytes, pending, onAction, onInspect }: ModelsTabProps) {
  const [view, setView] = useState<View>('box')
  const [adding, setAdding] = useState(false)
  const updates = box.filter((m) => m.update).length

  return (
    <div className="slots-tab">
      <div className="slots-bar">
        <Segmented<View>
          label={COPY.label.models}
          value={view}
          options={[
            { value: 'box', label: COPY.label.onBox },
            { value: 'catalog', label: COPY.label.catalog },
            { value: 'providers', label: COPY.label.providers },
          ]}
          onChange={setView}
        />
        {view === 'box' ? (
          <span className="slots-tools">
            {updates > 0 ? (
              <Button variant="ghost" size="sm" icon="update" onClick={() => onAction({ kind: 'update-all' })}>
                {COPY.label.updateAll} ({updates})
              </Button>
            ) : null}
            <Button variant="ghost" size="sm" icon="plus" onClick={() => setAdding(true)}>
              {COPY.label.addModel}
            </Button>
          </span>
        ) : null}
        {view === 'providers' ? (
          <Button variant="ghost" size="sm" icon="plus" onClick={() => onAction({ kind: 'add-repo' })}>
            {COPY.label.addProvider}
          </Button>
        ) : null}
      </div>

      {view === 'box' ? (
        <>
          {pulls.length > 0 ? (
            <ListGrid<PullRow>
              id="pulls"
              columns={pullColumns(pending, onAction)}
              groups={[{ key: 'pulls', rows: pulls }]}
              rowKey={(r) => r.id}
              empty={<EmptyState title={say('noDownloads')} />}
            />
          ) : null}
          <ListGrid<ModelRow>
            id="models"
            columns={boxColumns(pending, onAction, freeBytes)}
            groups={[{ key: 'box', rows: box }]}
            rowKey={(r) => r.id}
            empty={<EmptyState title={say('noModels')} />}
          />
        </>
      ) : null}

      {view === 'catalog' ? (
        <ListGrid<ModelRow>
          id="models"
          columns={catalogColumns(pending, onAction, freeBytes)}
          groups={[{ key: 'catalog', rows: catalog }]}
          rowKey={(r) => r.id}
          empty={<EmptyState title={say('noCatalog')} />}
        />
      ) : null}

      {view === 'providers' ? (
        <>
          <ListGrid<ProviderRow['models'][number]>
            id="providers"
            columns={providerColumns(pending, onAction)}
            groups={providers.map((p) => ({
              key: p.name,
              label: (
                <span className="slots-provider">
                  <StateMark tone={p.connected ? 'ok' : 'idle'} tip={p.connected ? COPY.state.connected : COPY.state.notInstalled} />
                  <span className="slots-provider-name">{p.name}</span>
                  <span className="slots-provider-desc">{p.description}</span>
                  <span className="slots-sp" aria-hidden="true" />
                  <IconButton icon="link" label={COPY.action.connect} onClick={() => onAction({ kind: 'test', provider: p })} />
                  <Menu
                    label={COPY.action.more}
                    items={[
                      { key: 'test', label: COPY.action.connect, icon: 'link', onSelect: () => onAction({ kind: 'test', provider: p }) },
                      {
                        key: 'remove',
                        label: COPY.action.remove,
                        icon: 'trash',
                        danger: true,
                        disabled: p.slots.length > 0,
                        tip: p.slots.length > 0 ? `${COPY.tip.inSlot} ${p.slots.join(', ')}` : undefined,
                        onSelect: () => onAction({ kind: 'remove', provider: p }),
                      },
                    ]}
                    trigger={<IconButton icon="dots" label={COPY.action.more} />}
                  />
                </span>
              ),
              rows: p.models,
            }))}
            rowKey={(r) => r.id}
            empty={<EmptyState title={say('noProviders')} />}
          />
        </>
      ) : null}

      {adding ? <AddModelModal onClose={() => setAdding(false)} onAction={onAction} onInspect={onInspect} /> : null}
    </div>
  )
}

/** Add a model: by its name on the model catalog, or by a file already on this box. */
function AddModelModal({
  onClose,
  onAction,
  onInspect,
}: {
  onClose(): void
  onAction(action: ModelAction): void
  onInspect(repo: string): Promise<{ id: string; name: string; bytes: number | null }[]>
}) {
  const [source, setSource] = useState<'repo' | 'file'>('repo')
  const [value, setValue] = useState('')
  const [files, setFiles] = useState<{ id: string; name: string; bytes: number | null }[] | null>(null)
  const [picked, setPicked] = useState('')
  const [pending, setPending] = useState(false)
  const [error, setError] = useState<string | null>(null)
  const repoOk = /^[^/\s]+\/[^/\s]+$/.test(value.trim())
  const fileOk = value.trim().length > 0
  const ready = source === 'repo' ? repoOk : fileOk

  const submit = async () => {
    if (!ready || pending) return
    setPending(true)
    setError(null)
    try {
      if (source === 'file') {
        onAction({ kind: 'add-file', path: value.trim() })
        onClose()
        return
      }
      if (files === null) {
        const found = await onInspect(value.trim())
        setFiles(found)
        setPicked(found[0]?.id ?? '')
        if (found.length === 0) setError(say('noFiles'))
        return
      }
      onAction({ kind: 'pull', id: picked })
      onClose()
    } catch (e) {
      setError(e instanceof Error ? e.message : String(e))
    } finally {
      setPending(false)
    }
  }

  return (
    <Modal
      title={COPY.label.addModel}
      open
      onClose={onClose}
      footer={
        <>
          <Button variant="ghost" onClick={onClose}>
            {COPY.action.cancel}
          </Button>
          <Button variant="primary" pending={pending} disabled={!ready || (files !== null && picked === '')} onClick={() => void submit()}>
            {source === 'repo' ? COPY.action.pull : COPY.action.add}
          </Button>
        </>
      }
    >
      <Segmented<'repo' | 'file'>
        label={COPY.label.addModel}
        value={source}
        options={[
          { value: 'repo', label: COPY.label.repo },
          { value: 'file', label: COPY.label.file },
        ]}
        onChange={setSource}
      />
      <Field label={source === 'repo' ? COPY.label.repo : COPY.label.file} error={ready ? undefined : source === 'repo' ? say('repoBadName') : say('fileEmpty')}>
        <TextInput value={value} onChange={setValue} mono invalid={!ready} label={source === 'repo' ? COPY.label.repo : COPY.label.file} />
      </Field>
      {files !== null ? (
        <Field label={COPY.label.file}>
          <Select
            label={COPY.label.file}
            value={picked}
            options={files.map((f) => ({ value: f.id, label: f.name }))}
            onChange={setPicked}
          />
        </Field>
      ) : null}
      {error ? <Banner tone="err" title={error} /> : null}
    </Modal>
  )
}
