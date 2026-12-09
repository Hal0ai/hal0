import { useState } from 'react'
import { useRoute } from '../../app/route'
import { Banner, Button, ConfirmModal, Drawer, EmptyState, Field, IconButton, KeyValue, Select, Unavailable, toast } from '../../ui'
import { COPY } from './copy'
import { askerOf, GALLERY_STEP, useDeleteImage, useGallery, type GalleryItem } from './api'

const ALL = ''
const YOU = '\u0000you'
const UNKNOWN = '\u0000unknown'
const keyOf = (i: GalleryItem): string => {
  const a = askerOf(i)
  return a === 'you' ? YOU : a === 'unknown' ? UNKNOWN : a
}
const who = (i: GalleryItem): string => {
  const a = askerOf(i)
  return a === 'you' ? COPY.label.you : a === 'unknown' ? COPY.label.unknown : a
}
const when = (t: number | string): string => new Date(typeof t === 'number' ? t * 1000 : t).toLocaleString()

const save = (i: GalleryItem) => {
  const a = document.createElement('a')
  a.href = i.url
  a.download = i.name
  a.click()
}

export function GalleryTab() {
  const [, nav] = useRoute()
  const [model, setModel] = useState(ALL)
  const [agent, setAgent] = useState(ALL)
  const [limit, setLimit] = useState(GALLERY_STEP)
  const [open, setOpen] = useState<GalleryItem | null>(null)
  const [deleting, setDeleting] = useState<GalleryItem | null>(null)
  const special = agent === YOU || agent === UNKNOWN
  const gallery = useGallery(model, special ? ALL : agent, special ? 100 : limit)
  const all = useGallery(ALL, ALL, 100)
  const del = useDeleteImage()
  if (gallery.status === 'loading') return null
  if (gallery.status === 'unavailable') return <Unavailable reason={gallery.reason} retry={gallery.retry} />
  const page = gallery.data
  const items = special ? page.items.filter((i) => keyOf(i) === agent) : page.items
  const total = special ? items.length : page.total
  const seen = all.status === 'ok' ? all.data.items : items
  const models = [...new Set([...seen.map((i) => i.model)])].sort()
  const keys = [...new Set(seen.map(keyOf))]
  const agents = [...keys.filter((k) => k !== YOU && k !== UNKNOWN).sort(), ...(keys.includes(YOU) ? [YOU] : []), ...(keys.includes(UNKNOWN) ? [UNKNOWN] : [])]
  const agentLabel = (k: string) => (k === YOU ? COPY.label.you : k === UNKNOWN ? COPY.label.unknown : k)
  const filtered = model !== ALL || agent !== ALL
  const copy = () =>
    void navigator.clipboard
      .writeText(open?.prompt ?? '')
      .then(() => toast(String(COPY.text.copied)))
      .catch(() => toast(String(COPY.text.copyFailed)))
  return (
    <div className="im-monitor">
      <div className="im-filters">
        <Field label={COPY.label.filterModel}>
          <Select label={COPY.label.filterModel} value={model} options={[{ value: ALL, label: COPY.label.allModels }, ...models.map((m) => ({ value: m, label: m }))]} onChange={(v) => { setModel(v); setLimit(GALLERY_STEP) }} />
        </Field>
        <Field label={COPY.label.filterAgent}>
          <Select label={COPY.label.filterAgent} value={agent} options={[{ value: ALL, label: COPY.label.allAgents }, ...agents.map((a) => ({ value: a, label: agentLabel(a) }))]} onChange={(v) => { setAgent(v); setLimit(GALLERY_STEP) }} />
        </Field>
      </div>
      {items.length === 0 ? (
        <EmptyState
          title={String(filtered ? COPY.text.noMatch : COPY.text.noImages)}
          action={
            filtered ? undefined : (
              <Button variant="ghost" onClick={() => nav({ area: 'image', tab: 'generate', params: {} })}>
                {COPY.label.toGenerate}
              </Button>
            )
          }
        />
      ) : (
        <ul className="im-grid">
          {items.map((i) => (
            <li key={i.name}>
              <button type="button" className="im-thumb" aria-label={i.prompt} data-tip={i.prompt} onClick={() => setOpen(i)}>
                <img src={i.url} alt={i.prompt} loading="lazy" />
              </button>
            </li>
          ))}
        </ul>
      )}
      {items.length < total ? (
        <Button variant="ghost" onClick={() => setLimit(limit + GALLERY_STEP)}>
          {COPY.label.more}
        </Button>
      ) : null}
      {del.error ? <Banner tone="err" title={String(COPY.text.deleteImageFailed)} /> : null}
      <Drawer
        title={open?.prompt ?? ''}
        open={open !== null}
        onClose={() => setOpen(null)}
        footer={
          open ? (
            <>
              <IconButton icon="copy" label={COPY.tip.copyPrompt} onClick={copy} />
              <IconButton icon="download" label={COPY.tip.download} onClick={() => save(open)} />
              <IconButton icon="trash" label={COPY.tip.deleteImage} onClick={() => setDeleting(open)} />
            </>
          ) : null
        }
      >
        {open ? (
          <>
            <img className="im-result" src={open.url} alt={open.prompt} />
            <KeyValue
              rows={[
                { label: COPY.label.model, value: open.model },
                { label: COPY.label.sizeField, value: open.size },
                { label: COPY.label.seed, value: open.seed == null ? null : String(open.seed) },
                { label: COPY.label.steps, value: open.steps == null ? null : String(open.steps) },
                { label: COPY.label.made, value: when(open.created) },
                { label: COPY.label.asker, value: who(open) },
              ].filter((r): r is { label: string; value: string } => r.value != null && r.value !== '')}
            />
          </>
        ) : null}
      </Drawer>
      <ConfirmModal
        title={COPY.tip.deleteImage}
        open={deleting !== null}
        onClose={() => setDeleting(null)}
        confirmLabel={COPY.action.delete}
        onConfirm={async () => {
          const name = deleting?.name
          setDeleting(null)
          if (!name) return
          await Promise.resolve(del.run(name))
            .then(() => setOpen(null))
            .catch(() => toast(String(COPY.text.deleteImageFailed)))
        }}
      >
        {String(COPY.text.deleteImageBody)}
      </ConfirmModal>
    </div>
  )
}
