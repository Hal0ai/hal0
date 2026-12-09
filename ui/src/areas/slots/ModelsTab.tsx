// The Models tab: what is on the box, what can be pulled and where a slot can point.
import { useState } from 'react'
import { toHuggingFaceToken } from '../../app/links'
import { toHash } from '../../app/route'
import { Banner, bytes, Button, Chip, EmptyState, Field, Icon, IconButton, ListGrid, Menu, Meter, Modal, Segmented, Select, SlotPill, StateMark, TextInput, type Column } from '../../ui'
import { COPY, say } from './copy'
import { JOB } from './SlotsTab'
import { catalogFit, ctxLabel, modelMark, type ModelRow, type ProviderRow, type PullRow, type SlotRow } from './rows'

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
  /** The slots a model can be put in, and the call that puts it there. */
  slots: SlotRow[]
  onPut(slot: string, modelId: string): Promise<void>
  adding: boolean
  onAddingChange(open: boolean): void
  onCheckUpdates(): void
  onOpen?(row: ModelRow): void
  onAddProvider(body: { name: string; url: string }): Promise<void>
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
  const note = [row.jobs[0] ? JOB[row.jobs[0]] : null, row.repo].filter(Boolean).join(' · ')
  return (
    <span className="slots-model-stack">
    <span className="slots-model">
      <span className="slots-model-name">{row.name}</span>
      {row.update ? <Chip tone="warn" tip={COPY.tip.updateChip}>{COPY.state.updateReady}</Chip> : null}
      {row.vision ? (
        <span className="slots-eye" data-tip={COPY.tip.vision}>
          <Icon name="eye" />
        </span>
      ) : null}
    </span>
    <span className="slots-model-note">{note || ' '}</span>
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
          <IconButton icon="put" label={COPY.action.put} pending={pending === r.id} onClick={() => onAction({ kind: 'put', model: { id: r.id, name: r.name, source: 'upstream', bytes: r.bytes, ctx: r.ctx, vision: false, jobs: ['text'], slots: [], loaded: [], update: false, onBox: false, repo: null, pull: null } })} />
        </span>
      ),
      phone: 4,
    },
  ]
}

export function ModelsTab({ box, catalog, pulls, providers, freeBytes, pending, onAction, onInspect, slots, onPut, adding, onAddingChange, onCheckUpdates, onAddProvider, onOpen }: ModelsTabProps) {
  const [view, setView] = useState<View>('box')
  const [query, setQuery] = useState('')
  const [putting, setPutting] = useState<ModelRow | null>(null)
  const [addingProvider, setAddingProvider] = useState(false)
  const updates = box.filter((m) => m.update).length
  const q = query.trim().toLowerCase()
  const match = (m: ModelRow) => q === '' || `${m.name} ${m.repo ?? ''}`.toLowerCase().includes(q)
  const act = (a: ModelAction) => (a.kind === 'put' && a.model ? setPutting(a.model) : onAction(a))

  return (
    <div className="slots-tab">
      <div className="slots-bar slots-bar-end">
        {view === 'box' ? (
          <span className="slots-tools">
            <IconButton icon="update" label={COPY.action.checkUpdates} onClick={onCheckUpdates} />
            {updates > 0 ? (
              <IconButton icon="download" label={`${COPY.label.updateAll} (${updates})`} onClick={() => onAction({ kind: 'update-all' })} />
            ) : null}
          </span>
        ) : null}
        {view === 'providers' ? (
          <Button variant="ghost" size="sm" icon="plus" onClick={() => setAddingProvider(true)}>
            {COPY.label.addProvider}
          </Button>
        ) : null}
      </div>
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
        {view !== 'providers' ? <TextInput value={query} onChange={setQuery} label={COPY.tip.searchModels} placeholder={COPY.tip.searchModels} /> : null}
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
            columns={boxColumns(pending, act, freeBytes)}
            groups={[{ key: 'box', rows: box.filter(match) }]}
            rowKey={(r) => r.id}
            onRowClick={onOpen}
            empty={<EmptyState title={say('noModels')} />}
          />
        </>
      ) : null}

      {view === 'catalog' ? (
        <ListGrid<ModelRow>
          id="models"
          columns={catalogColumns(pending, act, freeBytes)}
          groups={[{ key: 'catalog', rows: catalog.filter(match) }]}
          rowKey={(r) => r.id}
          empty={<EmptyState title={say('noCatalog')} />}
        />
      ) : null}

      {view === 'providers' ? (
        <>
          <ListGrid<ProviderRow['models'][number]>
            id="providers"
            columns={providerColumns(pending, act)}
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
                        disabled: p.slots.length > 0 || p.pinned,
                        tip: p.pinned ? COPY.tip.pinnedProvider : p.slots.length > 0 ? `${COPY.tip.inSlot} ${p.slots.join(', ')}` : undefined,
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

      {putting ? <PutModal model={putting} slots={slots} onClose={() => setPutting(null)} onPut={onPut} /> : null}
      {addingProvider ? <AddProviderModal onClose={() => setAddingProvider(false)} onAdd={onAddProvider} /> : null}
      {adding ? <AddModelModal onClose={() => onAddingChange(false)} onAction={onAction} onInspect={onInspect} /> : null}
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
      {source === 'repo' ? <p className="slots-note"><a href={toHash(toHuggingFaceToken())}>{say('hfTokenLink')}</a></p> : null}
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

/** Put a model in a slot: the slots of its kind, and what each would stop running. */
function PutModal({ model, slots, onClose, onPut }: { model: ModelRow; slots: SlotRow[]; onClose(): void; onPut(slot: string, modelId: string): Promise<void> }) {
  const fitting = slots.filter((s) => model.jobs.length === 0 || model.jobs.includes(s.job))
  const [picked, setPicked] = useState(fitting[0]?.name ?? '')
  const [pending, setPending] = useState(false)
  const [error, setError] = useState<string | null>(null)
  const submit = async () => {
    setPending(true)
    setError(null)
    try {
      await onPut(picked, model.id)
      onClose()
    } catch (e) {
      setError(e instanceof Error ? e.message : String(e))
    } finally {
      setPending(false)
    }
  }
  return (
    <Modal
      title={COPY.action.put}
      open
      onClose={onClose}
      footer={
        <>
          <Button variant="ghost" onClick={onClose}>
            {COPY.action.cancel}
          </Button>
          <Button variant="primary" pending={pending} disabled={picked === ''} onClick={() => void submit()}>
            {COPY.action.put}
          </Button>
        </>
      }
    >
      <p className="slots-note">{model.name}</p>
      {fitting.length === 0 ? (
        <p className="slots-note">{COPY.tip.noSlotForModel}</p>
      ) : (
        <div role="radiogroup" aria-label={COPY.label.slots} className="slots-pick">
          {fitting.map((s) => (
            <button key={s.name} type="button" role="radio" aria-checked={picked === s.name} className="slots-pick-row" onClick={() => setPicked(s.name)}>
              <SlotPill slot={s.name} kind={s.kind} off={s.state !== 'loaded'} />
              <span>{s.model ? `${COPY.label.replaces} ${s.model}` : COPY.label.noModel}</span>
            </button>
          ))}
        </div>
      )}
      {error ? <Banner tone="err" title={error} /> : null}
    </Modal>
  )
}

/** Add a provider: a name and the address of its API. The key is written on the Settings page. */
function AddProviderModal({ onClose, onAdd }: { onClose(): void; onAdd(body: { name: string; url: string }): Promise<void> }) {
  const [name, setName] = useState('')
  const [url, setUrl] = useState('')
  const [pending, setPending] = useState(false)
  const [error, setError] = useState<string | null>(null)
  const nameOk = /^[a-z0-9][a-z0-9_-]{0,63}$/.test(name)
  const urlOk = /^https?:\/\/\S+$/.test(url.trim())
  const submit = async () => {
    setPending(true)
    setError(null)
    try {
      await onAdd({ name, url: url.trim() })
      onClose()
    } catch (e) {
      setError(e instanceof Error ? e.message : String(e))
    } finally {
      setPending(false)
    }
  }
  return (
    <Modal
      title={COPY.label.addProvider}
      open
      onClose={onClose}
      footer={
        <>
          <Button variant="ghost" onClick={onClose}>
            {COPY.action.cancel}
          </Button>
          <Button variant="primary" pending={pending} disabled={!nameOk || !urlOk} onClick={() => void submit()}>
            {COPY.action.add}
          </Button>
        </>
      }
    >
      <Field label={COPY.label.name} error={name === '' || nameOk ? undefined : say('providerNameBad')}>
        <TextInput value={name} onChange={setName} mono label={COPY.label.name} />
      </Field>
      <Field label={COPY.label.address} error={url === '' || urlOk ? undefined : say('providerUrlBad')}>
        <TextInput value={url} onChange={setUrl} mono label={COPY.label.address} />
      </Field>
      {error ? <Banner tone="err" title={error} /> : null}
    </Modal>
  )
}
