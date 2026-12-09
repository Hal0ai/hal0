import { useState } from 'react'
import { Banner, Card, ConfirmModal, IconButton, ListGrid, StateMark, Unavailable, toast, type Column, type Tone } from '../../ui'
import { COPY } from './copy'
import { modelState, groupOf, useCancelInstall, useCatalog, useDeleteFile, useFiles, useInstall, useRemoveModel, type Action, type CatalogModel, type DiskFile, type ModelState } from './api'

const TONE: Record<ModelState, Tone> = { installing: 'warn', failed: 'err', wont_fit: 'err', installed: 'ok', partial: 'warn', empty: 'idle' }
const GROUPS = [
  { key: 'image', label: COPY.label.groupImage },
  { key: 'edit', label: COPY.label.groupEdit },
  { key: 'video', label: COPY.label.groupVideo },
  { key: 'upscale', label: COPY.label.groupUpscale },
] as const
const attempt = (fn: Action, failed: string) => () => void Promise.resolve(fn()).catch(() => toast(failed))

export function ModelsTab() {
  const [probe, setProbe] = useState(false)
  const catalog = useCatalog(probe)
  const files = useFiles()
  const install = useInstall()
  const cancelInstall = useCancelInstall()
  const remove = useRemoveModel()
  const deleteFile = useDeleteFile()
  const [removing, setRemoving] = useState<CatalogModel | null>(null)
  const [deleting, setDeleting] = useState<DiskFile | null>(null)
  if (catalog.status === 'loading') return null
  if (catalog.status === 'unavailable') return <Unavailable reason={catalog.reason} retry={catalog.retry} />
  const { models, store } = catalog.data
  const installing = models.some((m) => modelState(m) === 'installing')
  if (installing !== probe) setProbe(installing)

  const columns: Column<CatalogModel>[] = [
    { key: 'mark', header: '', kind: 'mark', phone: 'line', cell: (m) => <StateMark tone={TONE[modelState(m)]} tip={COPY.state[modelState(m)]} /> },
    { key: 'name', header: COPY.label.model, kind: 'text', phone: 'line', cell: (m) => m.label, tip: (m) => m.fit?.reason ?? m.label },
    { key: 'size', header: COPY.label.size, kind: 'num', phone: 'drop', cell: (m) => `${m.state === 'complete' ? m.approx_gb : m.missing_gb} GB` },
    { key: 'state', header: '', kind: 'pill', phone: 'drop', cell: (m) => (
        <span data-tip={m.fit?.reason ?? undefined}>{COPY.label[modelState(m)]}</span>
      ),
    },
    {
      key: 'actions',
      header: '',
      kind: 'actions',
      phone: 'line',
      cell: (m) => {
        const st = modelState(m)
        if (st === 'installing') return <IconButton icon="stop" label={COPY.tip.cancelInstall} onClick={attempt(() => cancelInstall.run(m.id), String(COPY.text.cancelInstallFailed))} />
        return (
          <>
            {m.state !== 'complete' ? <IconButton icon="download" label={`${COPY.tip.install} ${m.label}`} pending={install.pending} disabledReason={st === 'wont_fit' ? (m.fit?.reason ?? COPY.label.wont_fit) : undefined} onClick={attempt(() => install.run(m.id), String(COPY.text.installFailed))} /> : null}
            {m.state !== 'none' ? <IconButton icon="trash" label={`${COPY.tip.remove} ${m.label}`} onClick={() => setRemoving(m)} /> : null}
          </>
        )
      },
    },
  ]
  const failed = models.filter((m) => modelState(m) === 'failed')
  const other = files.status === 'ok' ? files.data.files : []
  return (
    <div className="im-monitor">
      {failed.map((m) => (
        <Banner key={m.id} tone="err" title={`${m.label}: ${m.job?.error ?? COPY.label.failed}`} />
      ))}
      <Card title={COPY.label.catalog} tip={store.free_gb != null ? `${COPY.label.free}: ${store.free_gb} GB` : undefined}>
        <ListGrid id="image-models" columns={columns} groups={GROUPS.map((g) => ({ key: g.key, label: g.label, rows: models.filter((m) => groupOf(m) === g.key) })).filter((g) => g.rows.length > 0)} rowKey={(m) => m.id} empty={String(COPY.text.noModels)} />
      </Card>
      <Card title={COPY.label.files}>
        <ListGrid
          id="image-files"
          head={false}
          columns={[
            { key: 'm', header: '', kind: 'mark', phone: 'line', cell: () => <StateMark tone="idle" tip={COPY.label.files} /> },
            { key: 'p', header: COPY.label.files, kind: 'text', phone: 'line', cell: (f) => `${f.subdir}/${f.relpath}` },
            { key: 's', header: '', kind: 'num', phone: 'drop', cell: (f) => (f.size_gb != null ? `${f.size_gb} GB` : '') },
            { key: 'x', header: '', kind: 'pill', phone: 'drop', cell: () => '' },
            { key: 'a', header: '', kind: 'actions', phone: 'line', cell: (f) => <IconButton icon="trash" label={`${COPY.tip.deleteFile} ${f.relpath}`} onClick={() => setDeleting(f)} /> },
          ]}
          groups={[{ key: 'f', rows: other }]}
          rowKey={(f) => `${f.subdir}/${f.relpath}`}
          empty={String(COPY.text.noFiles)}
        />
      </Card>
      <ConfirmModal
        title={removing ? `${COPY.tip.remove} ${removing.label}` : ''}
        open={removing !== null}
        onClose={() => setRemoving(null)}
        confirmLabel={COPY.action.remove}
        onConfirm={async () => {
          const id = removing?.id
          setRemoving(null)
          if (id) await Promise.resolve(remove.run(id)).catch(() => toast(String(COPY.text.removeFailed)))
        }}
      >
        {String(COPY.text.removeBody)}
      </ConfirmModal>
      <ConfirmModal
        title={deleting ? `${COPY.tip.deleteFile} ${deleting.relpath}` : ''}
        open={deleting !== null}
        onClose={() => setDeleting(null)}
        confirmLabel={COPY.action.remove}
        onConfirm={async () => {
          const f = deleting
          setDeleting(null)
          if (f) await Promise.resolve(deleteFile.run(f)).catch(() => toast(String(COPY.text.deleteFileFailed)))
        }}
      />
    </div>
  )
}
