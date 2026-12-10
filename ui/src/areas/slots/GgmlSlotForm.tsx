// The ggml-xdna slot form (#4628), ported from the 1.9 GgmlSlotForm.jsx: create and edit for an xdna
// slot (llama-server on the NPU). One editor for both entry points, the NPU tab's drawer and the Slots
// drawer's engine block. The xdna knobs are per slot (`[xdna]`); context is `[tune].ctx_size`;
// everything else is placement.
import { useMemo, useState } from 'react'
import { useAreaMutation, useAreaQuery } from '../../api/v2'
import { Banner, Button, Chip, Field, Segmented, Select, TextInput, toast } from '../../ui'
import { COPY, say } from './copy'
import {
  GGML_CTX_PRESETS, ggmlCreateBody, ggmlCtxError, ggmlEditBody, ggmlNameError, ggmlPickerRows, ggmlProfileOptions, ggmlVisibleRows, nextGgmlName,
  type GgmlDraft, type GgmlProfileRow,
} from './ggmlSlot'
import { fitMap, type XdnaFit } from './npuPanels'
import { lanePhase, type NpuSlot } from './npuSlots'
import { ROUTES } from './rows'
import { useNpuStart } from './useNpuStart'
import { XdnaFitChips } from './XdnaFitChips'

type Job = { (): Promise<void> }

export const GGML_ROUTES = { fit: '/api/runners/xdna/fit', knobs: '/api/runners/xdna/knobs' } as const

interface Knobs {
  pmodes: string[]
  env: { name: string; default: string | null; doc: string; fixed: boolean }[]
  host_xrt?: { doc?: string }
}
interface SlotConfig {
  model?: { default?: string } | null
  profile?: string | null
  tune?: { ctx_size?: number | null } | null
  autoload?: boolean
  xdna?: { pmode?: string | null; env?: Record<string, string>; host_xrt?: string | null } | null
}

const fmt = (n: number | null | undefined): string => (n == null ? COPY.label.dash : Number(n).toLocaleString('en-US'))

/** The saved draft: what the slot's config says now (edit) or the create defaults. */
function savedDraft(mode: 'create' | 'edit', slot: NpuSlot | undefined, cfg: SlotConfig | undefined, names: string[], initialModel?: string): GgmlDraft {
  if (mode === 'create') return { name: nextGgmlName(names), model: initialModel || null, profile: 'xdna', ctxSize: null, pmode: null, env: {}, host_xrt: null, autoload: false }
  const x = cfg?.xdna ?? {}
  return {
    name: slot?.name ?? '',
    model: cfg?.model?.default || slot?.model || null,
    profile: cfg?.profile || slot?.profile || 'xdna',
    ctxSize: cfg?.tune?.ctx_size ?? null,
    pmode: x.pmode ?? null,
    env: { ...(x.env ?? {}) },
    host_xrt: x.host_xrt ?? null,
    autoload: !!(cfg?.autoload ?? slot?.autoload),
  }
}

export interface GgmlSlotFormProps {
  mode: 'create' | 'edit'
  slot?: NpuSlot
  initialModel?: string
  onDone?(): void
  /** `full`: the whole create or edit form. `engine`: only the engine section with its own save. */
  variant?: 'full' | 'engine'
}

export function GgmlSlotForm({ mode, slot, initialModel, onDone, variant = 'full' }: GgmlSlotFormProps) {
  const engineOnly = variant === 'engine'
  const slotsQ = useAreaQuery<unknown[]>(['slots'], ROUTES.slots)
  const cfgQ = useAreaQuery<SlotConfig>(['slots', 'config', slot?.name ?? ''], slot ? ROUTES.config(slot.name) : '', { enabled: mode === 'edit' && !!slot })
  const modelsQ = useAreaQuery<{ models?: unknown[] }>(['models'], ROUTES.models)
  const fitQ = useAreaQuery<XdnaFit>(['xdna-fit'], GGML_ROUTES.fit, { select: fitMap })
  const knobsQ = useAreaQuery<Knobs>(['xdna-knobs'], GGML_ROUTES.knobs)
  const profilesQ = useAreaQuery<unknown[]>(['profiles'], ROUTES.profiles)
  const create = useAreaMutation<Record<string, unknown>>('POST', () => ROUTES.slots, { invalidate: [['slots'], ['npu-occupancy']] })
  const edit = useAreaMutation<{ name: string; body: Record<string, unknown> }>('PUT', (b) => ROUTES.config(b.name), { invalidate: [['slots'], ['npu-occupancy']], body: (b) => b.body })
  const del = useAreaMutation<{ name: string }>('DELETE', (b) => ROUTES.slot(b.name), { invalidate: [['slots'], ['npu-occupancy']] })
  const start = useNpuStart()

  const names = useMemo(() => (slotsQ.status === 'ok' && Array.isArray(slotsQ.data) ? slotsQ.data : []).map((s) => String((s as { name?: unknown })?.name ?? '')).filter(Boolean), [slotsQ])
  const cfg = cfgQ.status === 'ok' ? cfgQ.data : undefined
  const saved = savedDraft(mode, slot, cfg, names, initialModel)
  const [patch, setPatch] = useState<Partial<GgmlDraft>>({})
  const d: GgmlDraft = { ...saved, ...patch }
  const set = (p: Partial<GgmlDraft>) => setPatch((cur) => ({ ...cur, ...p }))
  const [err, setErr] = useState<string | null>(null)
  const [busy, setBusy] = useState(false)
  const [confirmDel, setConfirmDel] = useState(false)
  const [showAll, setShowAll] = useState(false)

  const fit = fitQ.status === 'ok' ? fitQ.data : {}
  const registry = useMemo(
    () => (modelsQ.status === 'ok' && Array.isArray(modelsQ.data.models) ? modelsQ.data.models : []).map((m) => {
      const o = m as { id?: string; type?: string; quant?: string | null; size_bytes?: number | null; installed?: boolean }
      return { id: String(o.id ?? ''), type: o.type, quant: o.quant ?? null, size: typeof o.size_bytes === 'number' && o.size_bytes > 0 ? `${(o.size_bytes / 1e9).toFixed(1)} GB` : null, installed: o.installed }
    }),
    [modelsQ],
  )
  const pickerRows = useMemo(() => ggmlPickerRows(registry, fit), [registry, fit])
  const visible = ggmlVisibleRows(pickerRows, showAll, d.model)
  const profileList = profilesQ.status === 'ok' && Array.isArray(profilesQ.data) ? profilesQ.data : []
  const profileOpts = ggmlProfileOptions(profileList as GgmlProfileRow[])
  const profileRow = (profileList as { name?: string; ctx_size?: number | null }[]).find((p) => p.name === d.profile)
  const knobs = knobsQ.status === 'ok' ? knobsQ.data : null
  const pmodes = knobs?.pmodes ?? []
  const envRows = knobs?.env ?? []
  const fixedNames = useMemo(() => envRows.filter((k) => k.fixed).map((k) => k.name), [envRows])

  const nameErr = mode === 'create' ? ggmlNameError(d.name, names) : null
  const ctxErr = d.ctxSize != null ? ggmlCtxError(d.ctxSize) : null
  const xrtErr = d.host_xrt && !d.host_xrt.startsWith('/') ? say('ggXrtAbsolute') : null
  const blocker = engineOnly ? xrtErr : nameErr || (mode === 'create' && !d.model ? say('ggPickModel') : null) || ctxErr || xrtErr
  const editBody = mode === 'edit' ? ggmlEditBody(d, saved, fixedNames) : {}
  // Before the slot config resolves `saved` is empty; saving against it could wipe a real [xdna] table.
  const cfgLoading = mode === 'edit' && cfgQ.status === 'loading'
  const dirty = engineOnly ? 'xdna' in editBody : Object.keys(editBody).length > 0
  const working = busy || cfgLoading

  const run = async (fn: Job) => {
    setErr(null)
    setBusy(true)
    try {
      await fn()
    } catch (e) {
      setErr(e instanceof Error ? e.message : say('ggRequestFailed'))
    } finally {
      setBusy(false)
    }
  }
  const createSlot = (startAfter: boolean) => run(async () => {
    await create.run(ggmlCreateBody(d, fixedNames))
    if (startAfter) {
      try {
        // A conflict opens the confirm; the drawer stays up under it and closes once it settles.
        if ((await start.run(d.name, 'load', { onSettled: onDone })) === 'prompted') return
      } catch (e) {
        toast(`${d.name}: ${e instanceof Error ? e.message : say('loadFailed')}`)
      }
    }
    onDone?.()
  })
  const save = (restart: boolean) => run(async () => {
    if (!slot) return
    if (dirty) await edit.run({ name: slot.name, body: editBody })
    const prompted = restart && (await start.run(slot.name, 'restart', { onSettled: onDone })) === 'prompted'
    setPatch({})
    if (!prompted) onDone?.()
  })
  // Engine variant: `{xdna}` only; restart when the slot is running.
  const saveEngine = () => run(async () => {
    if (!slot) return
    await edit.run({ name: slot.name, body: { xdna: editBody.xdna } })
    setPatch({})
    if (lanePhase(slot) !== 'off') {
      toast(say('ggEngineSaved'))
      try {
        if ((await start.run(slot.name, 'restart', { onSettled: onDone })) === 'prompted') return
      } catch (e) {
        toast(`${slot.name}: ${e instanceof Error ? e.message : say('restartFailed')}`)
      }
    }
    onDone?.()
  })
  const remove = () => run(async () => {
    if (!slot) return
    await del.run({ name: slot.name })
    onDone?.()
  })

  const setEnv = (name: string, value: string) => {
    const next = { ...d.env }
    if (value === '') delete next[name]
    else next[name] = value
    set({ env: next })
  }
  // The fit map can miss the slot's own model (still loading, alias); the slot payload carries it.
  const fitRow = (d.model ? fit[d.model] : undefined) ?? (mode === 'edit' && d.model === saved.model && slot?.xdnaPath ? { xdna_path: slot.xdnaPath, reason: slot.xdnaReason } : undefined)
  const ctxValue = d.ctxSize == null ? 'profile' : GGML_CTX_PRESETS.includes(d.ctxSize) ? String(d.ctxSize) : 'custom'
  const modelOptions = [
    ...(d.model && !visible.rows.some((r) => r.id === d.model) ? [{ value: d.model, label: d.model }] : []),
    ...(d.model ? [] : [{ value: '', label: COPY.label.pickModel }]),
    ...visible.rows.map((r) => ({
      value: r.id,
      label: [r.id, r.path, r.quant, r.size, r.installed ? null : COPY.label.notDownloaded, r.npuOk ? null : r.npuNote || COPY.label.npuImpractical].filter(Boolean).join(' · '),
    })),
  ]

  return (
    <div className="slots-ggml" data-testid="ggml-slot-form" data-mode={mode}>
      {!engineOnly ? (
        <>
          {mode === 'create' ? (
            <Field label={COPY.label.ggName} error={nameErr ?? undefined}>
              <TextInput mono value={d.name} invalid={nameErr !== null} onChange={(v) => set({ name: v.trim() })} />
            </Field>
          ) : null}
          <div className="slots-ggml-sec" data-testid="ggml-model-list">
            <span className="slots-ggml-lbl">{COPY.label.model}</span>
            {fitQ.status === 'loading' ? <p className="slots-note" data-testid="ggml-models-loading">{say('ggModelsLoading')}</p> : null}
            {fitQ.status === 'unavailable' ? (
              <p className="slots-note" data-testid="ggml-models-error">{say('ggModelsFailed')} <Button variant="ghost" size="sm" onClick={fitQ.retry}>{COPY.action.tryAgain}</Button></p>
            ) : null}
            {fitQ.status === 'ok' && pickerRows.length === 0 ? <p className="slots-note">{say('ggNoModels')}</p> : null}
            {fitQ.status === 'ok' && (pickerRows.length > 0 || d.model) ? (
              <>
                <Select label={COPY.label.model} value={d.model ?? ''} options={modelOptions} onChange={(v) => { if (v) set({ model: v }) }} />
                {visible.hidden > 0 || showAll ? (
                  <Button variant="ghost" size="sm" onClick={() => setShowAll((v) => !v)}>{showAll ? COPY.action.hideImpractical : `${COPY.action.showAll} (${visible.hidden})`}</Button>
                ) : null}
              </>
            ) : null}
          </div>
          <Field label={COPY.label.profile}>
            <Select label={COPY.label.profile} value={d.profile} options={profileOpts.filter((o) => !o.disabled || o.name === d.profile).map((o) => ({ value: o.name, label: o.name }))} onChange={(v) => set({ profile: v })} />
          </Field>
          <div className="slots-ggml-sec" data-testid="ggml-ctx-row">
            <span className="slots-ggml-lbl">{COPY.label.context}</span>
            <Segmented
              label={COPY.label.context}
              value={ctxValue}
              options={[{ value: 'profile', label: COPY.label.ggProfileCtx }, ...GGML_CTX_PRESETS.map((n) => ({ value: String(n), label: fmt(n) }))]}
              onChange={(v) => set({ ctxSize: v === 'profile' ? null : Number(v) })}
            />
            <TextInput
              mono
              label={COPY.label.ggCustomCtx}
              invalid={ctxErr !== null}
              placeholder={`${fmt(profileRow?.ctx_size)} ${COPY.label.ggFrom} ${d.profile || COPY.label.profile}`}
              value={d.ctxSize != null && !GGML_CTX_PRESETS.includes(d.ctxSize) ? String(d.ctxSize) : ''}
              onChange={(v) => { const n = v.replace(/[^0-9]/g, ''); set({ ctxSize: n === '' ? null : Number(n) }) }}
            />
            {ctxErr ? <p className="slots-lane-err" role="alert" data-testid="ggml-ctx-error">{ctxErr}</p> : null}
            <p className="slots-note">{say('ggHermes64')}</p>
          </div>
        </>
      ) : null}

      <div className="slots-ggml-sec" data-testid="ggml-pmode-row">
        <span className="slots-ggml-lbl">{COPY.label.ggPmode}</span>
        <Segmented label={COPY.label.ggPmode} value={d.pmode ?? ''} options={pmodes.map((p) => ({ value: p, label: p }))} onChange={(v) => set({ pmode: d.pmode === v ? null : v })} />
        <p className="slots-note">{say('ggHostSide')}</p>
      </div>

      <div className="slots-ggml-sec" data-testid="ggml-env">
        <span className="slots-ggml-lbl">{COPY.label.ggKnobs}</span>
        {envRows.map((k) => k.fixed ? (
          <div key={k.name} className="slots-ggml-knob" data-testid={`ggml-fixed-${k.name}`}>
            <span className="slots-npu-name">{k.name}</span>
            <Chip tip={COPY.tip.ggFixed}>{`${k.default ?? COPY.label.dash} · ${COPY.label.ggPinned}`}</Chip>
          </div>
        ) : (
          <div key={k.name} className="slots-ggml-knob" data-testid={`ggml-env-${k.name}`}>
            <span className="slots-npu-name">{k.name}</span>
            <TextInput mono label={k.name} placeholder={k.default ?? ''} value={d.env[k.name] ?? ''} onChange={(v) => setEnv(k.name, v)} />
            {k.doc ? <span className="slots-note">{k.doc}</span> : null}
          </div>
        ))}
      </div>

      {fitRow?.xdna_path === 'per-op' ? (
        <div className="slots-ggml-sec" data-testid="ggml-fit-row">
          <span className="slots-ggml-lbl">{COPY.label.ggNpuPath}</span>
          <div className="slots-npu-row"><XdnaFitChips row={fitRow} testid="ggml-form" /></div>
        </div>
      ) : null}

      <Field label={COPY.label.ggHostXrt} error={xrtErr ?? undefined}>
        <TextInput mono invalid={xrtErr !== null} placeholder={knobs?.host_xrt?.doc || '/opt/xilinx/xrt'} value={d.host_xrt ?? ''} onChange={(v) => set({ host_xrt: v === '' ? null : v })} />
      </Field>

      {!engineOnly ? (
        <div className="slots-ggml-sec" data-testid="ggml-advanced">
          <span className="slots-ggml-lbl">{COPY.label.ggAdvanced}</span>
          <div className="slots-ggml-knob"><span className="slots-npu-name">{COPY.label.ggPort}</span><span className="slots-npu-name" data-testid="ggml-port">{mode === 'edit' ? slot?.port ?? COPY.label.dash : COPY.label.ggAssigned}</span></div>
          <label className="slots-ggml-knob"><input type="checkbox" data-testid="ggml-autoload" checked={d.autoload} onChange={(e) => set({ autoload: e.target.checked })} /> <span>{COPY.label.ggAutoload}</span></label>
        </div>
      ) : null}

      {cfgLoading ? <p className="slots-note" data-testid="ggml-loading">{say('ggSettingsLoading')}</p> : null}
      {err ? <Banner tone="err" title={err} /> : null}
      {!engineOnly && mode === 'create' && blocker ? <p className="slots-note" data-testid="ggml-blocker">{blocker}</p> : null}

      <div className="slots-ggml-foot" data-testid="ggml-foot">
        {engineOnly ? (
          <>
            <span className="slots-note" data-testid="slot-xdna-note">{say('ggEngineNote')}</span>
            <span className="slots-role-gap" />
            <Button variant="ghost" size="sm" disabled={!dirty || !!blocker || working} pending={busy} onClick={() => void saveEngine()}>{COPY.action.saveEngine}</Button>
          </>
        ) : (
          <>
            {mode === 'edit' ? (
              confirmDel ? (
                <span className="slots-ggml-del">
                  <span className="slots-note">{`${COPY.action.delete} ${slot?.name ?? ''}?`}</span>
                  <Button variant="danger" size="sm" disabled={working} onClick={() => void remove()}>{COPY.action.deleteSlot}</Button>
                  <Button variant="ghost" size="sm" onClick={() => setConfirmDel(false)}>{COPY.action.keep}</Button>
                </span>
              ) : (
                <Button variant="danger" onClick={() => setConfirmDel(true)}>{COPY.action.delete}</Button>
              )
            ) : null}
            <span className="slots-role-gap" />
            {mode === 'create' ? (
              <>
                <Button variant="ghost" size="sm" disabled={!!blocker || working} onClick={() => void createSlot(false)}>{COPY.action.create}</Button>
                <Button variant="primary" size="sm" disabled={!!blocker || working} onClick={() => void createSlot(true)}>{COPY.action.createStart}</Button>
              </>
            ) : (
              <>
                <Button variant="ghost" size="sm" disabled={!dirty || !!blocker || working} onClick={() => void save(false)}>{COPY.action.save}</Button>
                <Button variant="primary" size="sm" disabled={!dirty || !!blocker || working} onClick={() => void save(true)}>{COPY.action.saveRestart}</Button>
              </>
            )}
          </>
        )}
      </div>
      {start.dialog}
    </div>
  )
}
