// The Add a model dialog: one dialog, three ways in (a folder, Hugging Face, the catalog).
// Every choice the dialog shows (the suggested quantisation, the fit, the projector) comes
// from the backend or from addModel.ts; this file only draws it.
import { useEffect, useMemo, useRef, useState, type ReactNode } from 'react'
import { api } from '../../api/client'
import { useAreaQuery } from '../../api/v2'
import { Banner, bytes, Button, Chip, Field, Modal, Segmented, Select, StateMark, Switch, TextInput } from '../../ui'
import { COPY, say } from './copy'
import {
  commitOutcome, defaultProjector, diskShort, draftVerdict, fitOf, modelIdOf, readCommit, readPull, readRepo, readScan, readSuggestion, repoFrom, repoOk,
  type PullView, type RepoInfo, type ScanResult, type Suggestion,
} from './addModel'
import { templateOptions } from './modelFacts'
import type { ModelRow } from './rows'

export type AddWay = 'folder' | 'hf' | 'catalog'

export interface AddModelDialogProps {
  /** The ids of the models already on this box; a folder row with one of these is not added twice. */
  known?: string[]
  /** Where it opens: the Models tab opens on a folder; a catalog row opens on the catalog with that row. */
  way?: AddWay
  repo?: string
  catalog: ModelRow[]
  /** Free memory in bytes; 0 when unknown. */
  freeBytes: number
  onClose(): void
  /** Called after something was added or a download began, so the lists refresh. */
  onChanged(): void
}

const PULLS = '/api/models/pulls'
interface Step {
  (): PromiseLike<unknown>
}
const errText = (e: unknown, fallback: string) => (e instanceof Error && e.message ? e.message : fallback)

const SKIP_TEXT: Record<string, () => string> = {
  outside_model_roots: () => say('skipOutside'),
  image_asset: () => say('skipImage'),
  path_has_surrounding_whitespace: () => say('skipWhitespace'),
}
/** A catalog row as the list shows it: the name and the size; the fit is a mark beside the list. */
function catalogLabel(r: ModelRow): string {
  return r.bytes ? `${r.name} · ${bytes(r.bytes)}` : r.name
}

const compact = (n: number) => new Intl.NumberFormat('en', { notation: 'compact', maximumFractionDigits: 1 }).format(n)

const wayLabel: Record<AddWay, string> = { folder: COPY.label.folder, hf: COPY.label.huggingFace, catalog: COPY.label.catalog }

const skipWhy = (reason: string) => (reason.startsWith('models.halogen') ? say('skipCompanion') : (SKIP_TEXT[reason] ?? (() => say('skipOther')))())

export function AddModelDialog({ known = [], way: first = 'folder', repo: firstRepo = '', catalog, freeBytes, onClose, onChanged }: AddModelDialogProps) {
  const [way, setWay] = useState<AddWay>(first)
  const hardwareQ = useAreaQuery<{ disk_free_mb?: number }>(['hardware'], '/api/hardware')
  const freeDisk = hardwareQ.status === 'ok' && typeof hardwareQ.data.disk_free_mb === 'number' && hardwareQ.data.disk_free_mb > 0 ? hardwareQ.data.disk_free_mb * 1024 * 1024 : null
  // A download in flight keeps the dialog on it: the footer is the download's, not the way's.
  const [job, setJob] = useState<string | null>(null)

  return (
    <Modal title={COPY.label.addModel} open size="lg" onClose={onClose}>
      <div className="slots-add" role="tabpanel" aria-label={wayLabel[way]}>
      {job === null ? (
        <Segmented<AddWay>
          as="tabs"
          label={COPY.label.addWays}
          value={way}
          options={[
            { value: 'folder', label: COPY.label.folder },
            { value: 'hf', label: COPY.label.huggingFace },
            { value: 'catalog', label: COPY.label.catalog },
          ]}
          onChange={setWay}
        />
      ) : null}
      {way === 'folder' ? <FolderWay known={new Set(known)} onClose={onClose} onChanged={onChanged} /> : null}
      {way === 'hf' ? <RepoWay initial={firstRepo} freeBytes={freeBytes} freeDisk={freeDisk} job={job} setJob={setJob} onClose={onClose} onChanged={onChanged} /> : null}
      {way === 'catalog' ? <CatalogWay catalog={catalog} initial={firstRepo} freeBytes={freeBytes} freeDisk={freeDisk} job={job} setJob={setJob} onClose={onClose} onChanged={onChanged} /> : null}
      </div>
    </Modal>
  )
}

/** A dialog body with its own footer: Modal's footer prop is for the whole dialog, these ways differ. */
function Footer({ children, why }: { children: ReactNode; why?: string | null }) {
  return (
    <div className="slots-add-foot">
      {why ? <span className="slots-why" role="note">{why}</span> : null}
      {children}
    </div>
  )
}

// ── Folder ──────────────────────────────────────────────────────────────────

function FolderWay({ known, onClose, onChanged }: { known: Set<string>; onClose(): void; onChanged(): void }) {
  const [path, setPath] = useState('')
  const [deep, setDeep] = useState(true)
  const [scan, setScan] = useState<ScanResult | null>(null)
  const [picked, setPicked] = useState<Set<string>>(new Set())
  const [busy, setBusy] = useState<'scan' | 'add' | null>(null)
  const [error, setError] = useState<string | null>(null)
  const [note, setNote] = useState<{ tone: 'ok' | 'warn' | 'err'; text: string } | null>(null)
  const [refused, setRefused] = useState<{ path: string; reason: string }[]>([])

  const run = async () => {
    if (path.trim() === '' || busy) return
    setBusy('scan')
    setError(null)
    setNote(null)
    setRefused([])
    try {
      const res = readScan(await api<unknown>('/api/models/scan/preview', { method: 'POST', body: { paths: [path.trim()], recursive: deep } }))
      setScan(res)
      setPicked(new Set(res.rows.filter((r) => r.identified && !known.has(r.id)).map((r) => r.path)))
      if (res.rows.length === 0 && res.skipped.some((s) => s.reason === 'outside_model_roots')) setError(say('scanOutside'))
    } catch (e) {
      setScan(null)
      setError(errText(e, say('scanUnreadable')))
    } finally {
      setBusy(null)
    }
  }

  const add = async () => {
    if (!scan || picked.size === 0 || busy) return
    setBusy('add')
    setError(null)
    try {
      const rows = scan.rows.filter((r) => picked.has(r.path)).map((r) => ({ path: r.path, id: r.id }))
      // One call registers every row; a row it refuses comes back in `skipped` and the rest are in.
      const out = readCommit(await api<unknown>('/api/models/scan', { method: 'POST', body: { rows } }))
      const outcome = commitOutcome(rows.length, out)
      if (out.added.length > 0) onChanged()
      if (outcome === 'all') {
        setNote({ tone: 'ok', text: say('commitDone') })
        onClose()
        return
      }
      // Only the refused rows stay selected, so a second press retries just those.
      const refusedPaths = new Set(out.skipped.map((s) => s.path))
      setScan({ ...scan, rows: scan.rows.filter((r) => refusedPaths.has(r.path) || !out.added.includes(r.id)) })
      setPicked(new Set(rows.map((r) => r.path).filter((p) => refusedPaths.has(p))))
      setRefused(out.skipped)
      setNote({ tone: outcome === 'partial' ? 'warn' : 'err', text: outcome === 'partial' ? say('commitPartial') : say('commitNone') })
    } catch (e) {
      setError(errText(e, say('addFailed')))
    } finally {
      setBusy(null)
    }
  }

  const toggle = (p: string) =>
    setPicked((cur) => {
      const next = new Set(cur)
      if (next.has(p)) next.delete(p)
      else next.add(p)
      return next
    })

  const found = scan?.rows.filter((r) => r.identified) ?? []
  const unknown = scan?.rows.filter((r) => !r.identified) ?? []
  const why = path.trim() === '' ? say('whyNeedFolder') : scan && picked.size === 0 ? say('whyPickRows') : null

  return (
    <>
      <Field label={COPY.label.folderPath}>
        <TextInput value={path} onChange={(v) => { setPath(v); setScan(null) }} mono label={COPY.label.folderPath} onCommit={() => void run()} />
      </Field>
      <div className="slots-add-row">
        <Switch checked={deep} label={COPY.label.subfolders} onChange={setDeep} />
        <span>{COPY.label.subfolders}</span>
      </div>
      {error ? <Banner tone="err" title={error} /> : null}
      {note ? <Banner tone={note.tone} title={note.text} /> : null}
      {scan && found.length === 0 && unknown.length === 0 && !error ? <Banner tone="info" title={say('scanNothing')} /> : null}
      {found.length > 0 ? (
        <ul className="slots-add-list" aria-label={COPY.label.foundHead}>
          {found.map((r) => (
            <li key={r.path} className="slots-add-row" data-testid="scan-row">
              <input type="checkbox" checked={picked.has(r.path)} disabled={known.has(r.id)} onChange={() => toggle(r.path)} aria-label={r.label} />
              <span className="slots-add-name" title={r.rawName !== '' && r.rawName !== r.label ? r.rawName : r.path}>{r.label}</span>
              {known.has(r.id) ? <Chip>{say('alreadyAdded')}</Chip> : null}
              <span className="slots-add-facts">
                {[r.kind, r.quant, r.bytes > 0 ? bytes(r.bytes) : null, r.ctx ? `${Math.round(r.ctx / 1024)}K` : null].filter(Boolean).join(' · ')}
              </span>
              {r.vision ? <Chip tone="accent" tip={COPY.tip.visionChip}>{COPY.label.vision}</Chip> : null}
              {refused.find((x) => x.path === r.path) ? <span className="slots-add-why">{skipWhy(refused.find((x) => x.path === r.path)?.reason ?? '')}</span> : null}
            </li>
          ))}
        </ul>
      ) : null}
      {unknown.length > 0 || (scan?.skipped.length ?? 0) > 0 ? (
        <div className="slots-add-unknown" data-testid="scan-unknown">
          <p className="slots-note">{say('scanUnknown')}</p>
          <ul className="slots-add-list" aria-label={COPY.label.unidentifiedHead}>
            {unknown.map((r) => (
              <li key={r.path} className="slots-add-row">
                <span className="slots-add-name">{r.path}</span>
              </li>
            ))}
            {(scan?.skipped ?? []).map((s) => (
              <li key={`s-${s.path}`} className="slots-add-row">
                <span className="slots-add-name">{s.path}</span>
                <span className="slots-add-why">{skipWhy(s.reason)}</span>
              </li>
            ))}
          </ul>
        </div>
      ) : null}
      <Footer why={why}>
        <Button variant="ghost" onClick={onClose}>{COPY.action.cancel}</Button>
        {scan === null || found.length === 0 ? (
          <Button variant="primary" pending={busy === 'scan'} disabled={path.trim() === ''} tip={why ?? undefined} onClick={() => void run()}>{COPY.action.scan}</Button>
        ) : (
          <Button variant="primary" pending={busy === 'add'} disabled={picked.size === 0} tip={why ?? undefined} onClick={() => void add()}>{COPY.action.addSelected}</Button>
        )}
      </Footer>
    </>
  )
}

// ── Hugging Face and catalog: the choice step and the pull ─────────────────

interface WayProps {
  freeBytes: number
  freeDisk: number | null
  job: string | null
  setJob(id: string | null): void
  onClose(): void
  onChanged(): void
}

function RepoWay({ initial, ...rest }: WayProps & { initial: string }) {
  const [value, setValue] = useState(initial)
  const [hits, setHits] = useState<{ id: string; downloads: number; gated: boolean }[]>([])
  const [searched, setSearched] = useState(false)
  const [error, setError] = useState<string | null>(null)
  const [info, setInfo] = useState<{ repo: string; data: RepoInfo } | null>(null)
  const [busy, setBusy] = useState(false)

  const look = async (target?: string) => {
    const repo = repoFrom(target ?? value)
    if (busy || rest.job) return
    setBusy(true)
    setError(null)
    setInfo(null)
    try {
      if (!repoOk(repo)) {
        // Not owner/name: search instead of failing.
        const res = await api<{ results?: { id: string; downloads?: number; gated?: boolean }[] }>(`/api/hf/search?q=${encodeURIComponent(repo)}&limit=8`)
        setHits((res.results ?? []).map((h) => ({ id: h.id, downloads: typeof h.downloads === 'number' ? h.downloads : 0, gated: h.gated === true })))
        setSearched(true)
        return
      }
      setHits([])
      const data = readRepo(await api<unknown>('/api/models/inspect', { method: 'POST', body: { hf_repo: repo } }))
      if (data.variants.length === 0) setError(say('repoNoFiles'))
      else setInfo({ repo, data })
    } catch (e) {
      setError(errText(e, say('lookUpFailed')))
    } finally {
      setBusy(false)
    }
  }

  const first = useRef(initial)
  useEffect(() => {
    if (first.current && repoOk(first.current)) void look(first.current)
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [])

  return (
    <>
      {rest.job === null ? (
        <>
          <Field label={COPY.label.repo}>
            <TextInput value={value} onChange={(v) => { setValue(v); setInfo(null); setSearched(false) }} mono label={COPY.label.repo} onCommit={() => void look()} />
          </Field>
          {error ? <Banner tone="err" title={error} /> : null}
          {searched && hits.length === 0 && !error ? <Banner tone="info" title={say('searchNone')} /> : null}
          {hits.length > 0 ? (
            <ul className="slots-add-list" aria-label={COPY.label.searchResults}>
              {hits.map((h) => (
                <li key={h.id} className="slots-add-row" data-testid="hf-hit">
                  <span className="slots-add-name" title={h.id}>{h.id}</span>
                  <span className="slots-add-facts">{h.downloads > 0 ? `${compact(h.downloads)} ${COPY.label.downloadsCount}` : ''}</span>
                  {h.gated ? <Chip tone="warn" tip={COPY.tip.gatedRepo}>{COPY.label.gated}</Chip> : null}
                  <Button variant="ghost" onClick={() => { setValue(h.id); void look(h.id) }}>{COPY.action.select}</Button>
                </li>
              ))}
            </ul>
          ) : null}
        </>
      ) : null}
      {info || rest.job ? <Choose repo={info?.repo ?? value} data={info?.data ?? null} {...rest} /> : null}
      {!info && rest.job === null ? (
        <Footer why={value.trim() === '' ? say('whyNeedRepo') : null}>
          <Button variant="ghost" onClick={rest.onClose}>{COPY.action.cancel}</Button>
          <Button variant="primary" pending={busy} disabled={value.trim() === ''} tip={value.trim() === '' ? say('whyNeedRepo') : undefined} onClick={() => void look()}>{COPY.action.lookUp}</Button>
        </Footer>
      ) : null}
    </>
  )
}

function CatalogWay({ catalog, initial, ...rest }: WayProps & { catalog: ModelRow[]; initial: string }) {
  const rows = useMemo(() => catalog.filter((r) => r.repo && !r.onBox), [catalog])
  const [repo, setRepo] = useState(initial && rows.some((r) => r.repo === initial) ? initial : '')
  const [data, setData] = useState<RepoInfo | null>(null)
  const [error, setError] = useState<string | null>(null)
  const pickedRow = rows.find((r) => r.repo === repo) ?? null

  useEffect(() => {
    if (!repo) return
    let live = true
    setData(null)
    setError(null)
    api<unknown>('/api/models/inspect', { method: 'POST', body: { hf_repo: repo } })
      .then((raw) => {
        if (live) setData(readRepo(raw))
      })
      .catch((e: unknown) => {
        if (live) setError(errText(e, say('lookUpFailed')))
      })
    return () => {
      live = false
    }
  }, [repo])

  return (
    <>
      {rest.job === null ? (
        <Field label={COPY.label.catalog}>
          {pickedRow?.bytes ? (
            <span className="slots-add-facts" data-testid="catalog-fit">
              {bytes(pickedRow.bytes)}{' '}
              {(() => {
                const fit = fitOf(pickedRow.bytes, rest.freeBytes)
                return fit === 'no' ? <StateMark tone="err" tip={COPY.state.tooBig} /> : fit === 'tight' ? <StateMark tone="warn" tip={COPY.state.tight} /> : fit === 'fits' ? <StateMark tone="ok" tip={COPY.state.fits} /> : null
              })()}
            </span>
          ) : null}
          <Select label={COPY.label.catalog} value={repo} options={[{ value: '', label: COPY.label.pickModel }, ...rows.map((r) => ({ value: r.repo ?? '', label: catalogLabel(r) }))]} onChange={setRepo} />
        </Field>
      ) : null}
      {error ? <Banner tone="err" title={error} /> : null}
      {data || rest.job ? <Choose repo={repo} data={data} {...rest} /> : null}
      {!data && rest.job === null ? (
        <Footer why={repo === '' ? say('whyPickModel') : null}>
          <Button variant="ghost" onClick={rest.onClose}>{COPY.action.cancel}</Button>
          {repo === '' ? <Button variant="primary" disabled tip={say('whyPickModel')}>{COPY.action.pull}</Button> : null}
        </Footer>
      ) : null}
    </>
  )
}

/** The choice step: a quantisation with its fit, the projector, an optional draft model, then the pull. */
function Choose({ repo, data, freeBytes, freeDisk, job, setJob, onClose, onChanged }: WayProps & { repo: string; data: RepoInfo | null }) {
  const [quant, setQuant] = useState('')
  const [projector, setProjector] = useState('')
  const [draft, setDraft] = useState('')
  const [suggestion, setSuggestion] = useState<Suggestion | null>(null)
  const [draftError, setDraftError] = useState<string | null>(null)
  // The chat template to pin at pull time; auto keeps the one the model file ships (1.9: model-modals.jsx:42).
  const [template, setTemplate] = useState('auto')
  const templatesQ = useAreaQuery<unknown>(['chat-templates'], '/api/chat-templates')
  const templates = templateOptions(templatesQ.status === 'ok' ? templatesQ.data : null)
  const [starting, setStarting] = useState(false)
  const [error, setError] = useState<string | null>(null)

  // The suggestion is the backend's; the dialog preselects it and shows its reason.
  useEffect(() => {
    if (!data) return
    let live = true
    api<unknown>('/api/models/suggest-quant', { method: 'POST', body: { options: data.variants.filter((v) => v.complete).map((v) => ({ quant: v.quant, size_bytes: v.bytes })) } })
      .then((raw) => {
        if (!live) return
        const s = readSuggestion(raw)
        setSuggestion(s)
        const pick = data.variants.find((v) => v.complete && s.quant && v.quant.toUpperCase() === s.quant) ?? data.variants.find((v) => v.complete)
        setQuant((cur) => cur || (pick?.id ?? ''))
      })
      .catch(() => {
        if (live) setQuant((cur) => cur || (data.variants.find((v) => v.complete)?.id ?? ''))
      })
    return () => {
      live = false
    }
  }, [data])

  const chosen = data?.variants.find((v) => v.id === quant) ?? null
  useEffect(() => {
    if (!data || !chosen) return
    setProjector(defaultProjector(data.projectors, chosen.quant)?.id ?? '')
  }, [data, chosen?.id]) // eslint-disable-line react-hooks/exhaustive-deps

  const pickDraft = async (id: string) => {
    setDraft(id)
    setDraftError(null)
    const d = data?.drafts.find((x) => x.id === id)
    if (!d || !chosen) return
    try {
      const res = await api<{ fit?: { ok?: boolean; reasons?: unknown } }>('/api/models/inspect-draft', { method: 'POST', body: { hf_repo: repo, hf_filename: chosen.id, draft_repo: d.repo || repo, draft_filename: d.id } })
      if (res.fit && res.fit.ok === false) setDraftError(draftVerdict(res.fit.reasons, say('draftMismatch')))
    } catch (e) {
      setDraftError(errText(e, say('draftMismatch')))
    }
  }

  const need = (chosen?.bytes ?? 0) + (data?.projectors.find((p) => p.id === projector)?.bytes ?? 0) + (data?.drafts.find((d) => d.id === draft)?.bytes ?? 0)
  const noDisk = diskShort(need, freeDisk)
  const why = !chosen ? say('whyPickQuant') : noDisk ? say('whyDiskShort') : null

  const start = async () => {
    if (!chosen || why || starting) return
    setStarting(true)
    setError(null)
    const id = modelIdOf(chosen.id)
    const d = data?.drafts.find((x) => x.id === draft)
    try {
      await api(`/api/models/${encodeURIComponent(id)}/pull`, {
        method: 'POST',
        body: { hf_repo: repo, hf_filename: chosen.id, ...(template !== 'auto' ? { chat_template: template } : {}), ...(projector ? { mmproj_filename: projector } : {}), ...(d ? { draft_filename: d.id, draft_repo: d.repo || repo } : {}) },
      })
      onChanged()
      setJob(id)
    } catch (e) {
      setError(errText(e, say('pullFailed')))
    } finally {
      setStarting(false)
    }
  }

  if (job) return <Progress id={job} onClose={onClose} onChanged={onChanged} restart={() => { setJob(null); void start() }} freeDisk={freeDisk} need={need} />
  if (!data) return null

  return (
    <>
      <Field label={COPY.label.quantisation}>
        <ul className="slots-add-list" aria-label={COPY.label.quantisation}>
          {data.variants.map((v) => {
            const fit = fitOf(v.bytes, freeBytes)
            const suggested = suggestion?.quant !== null && suggestion?.quant === v.quant.toUpperCase()
            return (
              <li key={v.id} className="slots-add-row" data-testid="quant-row">
                <input type="radio" name="quant" checked={quant === v.id} disabled={!v.complete} onChange={() => setQuant(v.id)} aria-label={v.quant || v.id} />
                <span className="slots-add-name">{v.quant || v.id}</span>
                <span className="slots-add-facts">{bytes(v.bytes)}</span>
                {suggested ? <Chip tone="ok">{COPY.label.suggestedMark}</Chip> : null}
                {fit === 'no' ? <StateMark tone="err" tip={COPY.state.tooBig} /> : fit === 'tight' ? <StateMark tone="warn" tip={COPY.state.tight} /> : fit === 'fits' ? <StateMark tone="ok" tip={COPY.state.fits} /> : null}
              </li>
            )
          })}
        </ul>
      </Field>
      {suggestion?.reason ? <p className="slots-note" data-testid="suggest-reason">{suggestion.reason}</p> : null}
      {data.projectors.length > 0 ? (
        <Field label={COPY.label.projector}>
          <Select
            label={COPY.label.projector}
            value={projector}
            options={[{ value: '', label: COPY.label.noneChoice }, ...data.projectors.map((p) => ({ value: p.id, label: `${p.quant || p.id} · ${bytes(p.bytes)}` }))]}
            onChange={setProjector}
          />
        </Field>
      ) : null}
      {data.drafts.length > 0 ? (
        <Field label={COPY.label.draftModel} error={draftError ?? undefined}>
          <Select
            label={COPY.label.draftModel}
            value={draft}
            options={[{ value: '', label: COPY.label.noneChoice }, ...data.drafts.map((d) => ({ value: d.id, label: `${d.id} · ${bytes(d.bytes)}` }))]}
            onChange={(v) => void pickDraft(v)}
          />
        </Field>
      ) : null}
      <Field label={COPY.label.chatTemplate} tip={COPY.tip.templateTip}>
        <Select
          label={COPY.label.chatTemplate}
          value={template}
          options={templates.map((t) => ({ value: t.id, label: t.id === 'auto' ? `${t.label} · ${COPY.label.templateEmbedded}` : t.broken ? `${t.label} · ${COPY.label.templateBroken}` : t.label }))}
          onChange={setTemplate}
        />
      </Field>
      {error ? <Banner tone="err" title={error} /> : null}
      {noDisk ? <Banner tone="err" title={say('whyDiskShort')} /> : null}
      <Footer why={why}>
        <Button variant="ghost" onClick={onClose}>{COPY.action.cancel}</Button>
        <Button variant="primary" pending={starting} disabled={why !== null || draftError !== null} tip={why ?? undefined} onClick={() => void start()}>{COPY.action.pull}</Button>
      </Footer>
    </>
  )
}

/** One download: progress per file, stop, resume, and what went wrong. Polls the pulls list. */
function Progress({ id, onClose, onChanged, restart, freeDisk, need }: { id: string; onClose(): void; onChanged(): void; restart(): void; freeDisk: number | null; need: number }) {
  const q = useAreaQuery<Record<string, unknown>[]>(['model-pulls'], PULLS, { refetchMs: 1500 })
  const row = q.status === 'ok' ? (q.data.find((p) => p.model_id === id) ?? null) : null
  const pull: PullView | null = row ? readPull(row) : null
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState<string | null>(null)
  const done = pull?.state === 'completed'

  useEffect(() => {
    if (done) onChanged()
  }, [done]) // eslint-disable-line react-hooks/exhaustive-deps

  const call = async (fn: Step, fallback: string) => {
    setBusy(true)
    setError(null)
    try {
      await fn()
      onChanged()
    } catch (e) {
      setError(errText(e, fallback))
    } finally {
      setBusy(false)
    }
  }
  const stop = () => call(() => api(`/api/models/${encodeURIComponent(id)}/pull/cancel`, { method: 'POST' }), say('cancelFailed'))
  const dismiss = async () => {
    await call(() => api(`${PULLS}/${encodeURIComponent(id)}`, { method: 'DELETE' }), say('cancelFailed'))
    onClose()
  }
  const outOfDisk = pull?.state === 'failed' && (/disk|space|storage/i.test(pull.error ?? '') || diskShort(need, freeDisk))

  return (
    <>
      <div className="slots-add-progress" data-testid="pull-progress" data-state={pull?.state ?? 'queued'}>
        <span className="slots-add-name">{id}</span>
        <progress max={100} value={pull?.percent ?? 0} aria-label={COPY.label.percent} />
        <span className="slots-add-facts">{pull && pull.totalBytes > 0 ? `${bytes(pull.doneBytes)} / ${bytes(pull.totalBytes)}` : ''}</span>
      </div>
      {pull && pull.files.length > 1 ? (
        <ul className="slots-add-list" aria-label={COPY.label.pullFiles}>
          {pull.files.map((f) => (
            <li key={f.name} className="slots-add-row">
              <span className="slots-add-name">{f.name}</span>
              <span className="slots-add-facts">{f.percent}%</span>
            </li>
          ))}
        </ul>
      ) : null}
      {pull?.state === 'failed' ? <Banner tone="err" title={outOfDisk ? say('pullDiskShort') : (pull.error ?? say('pullFailed'))} /> : null}
      {pull?.state === 'cancelled' ? <Banner tone="warn" title={say('pullStopped')} /> : null}
      {done ? <Banner tone="ok" title={say('pullDone')} /> : null}
      {error ? <Banner tone="err" title={error} /> : null}
      <Footer>
        {done ? (
          <Button variant="primary" onClick={onClose}>{COPY.action.close}</Button>
        ) : pull?.state === 'failed' || pull?.state === 'cancelled' ? (
          <>
            <Button variant="ghost" pending={busy} onClick={() => void dismiss()}>{COPY.action.dismiss}</Button>
            <Button variant="primary" onClick={restart}>{pull.state === 'cancelled' ? COPY.action.resume : COPY.action.tryAgain}</Button>
          </>
        ) : (
          <>
            <Button variant="ghost" onClick={onClose}>{COPY.action.close}</Button>
            <Button variant="primary" pending={busy} onClick={() => void stop()}>{COPY.action.stopPull}</Button>
          </>
        )}
      </Footer>
    </>
  )
}
