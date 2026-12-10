// The FLM lane (Slots, NPU, Lanes), ported from the 1.9 FlmLane.jsx (#4628): one FLM process serves
// chat, speech-to-text and embeddings, drawn as one card per role. The lane header starts, stops and
// restarts the process; each role card has its own switch, and the chat card picks the chat model.
//
// A switch or a model pick applies at once (one config write, then one restart). While FLM runs, that
// restart pauses the other running roles, so a confirm names them first; switching off the last running
// role stops FLM. With FLM stopped nothing is interrupted. A model that is not installed downloads
// first; if the anchor's config changes while it downloads, nothing is written.
import { useEffect, useMemo, useRef, useState } from 'react'
import { useQueryClient } from '@tanstack/react-query'
import { useAreaMutation, useAreaQuery } from '../../api/v2'
import { Button, ConfirmModal, Select, StateMark, Switch, toast } from '../../ui'
import { COPY, say } from './copy'
import { LaneControls } from './LaneControls'
import { bundledFlmModel, capEnabled, cfgFingerprint, draftBody, planModelPick, planRoleToggle, savedFlm, type FlmCap, type FlmPlan } from './flmDraft'
import { flmPickerOptions, formatFlmSize, normalizeFlmCatalog, type FlmCatalog } from './flmCatalog'
import { laneMark, laneReadout, roleMark } from './npuLane'
import { flmAnchor, lanePhase, type NpuSlot } from './npuSlots'
import { pullAndWait, type PullProgress } from './npuPull'
import { ROUTES } from './rows'
import { useNpuStart } from './useNpuStart'

const DRIFT = 'flm-config-drift'
const AWAIT_CFG_MS = 10_000

/** The non-chat roles, each served by the anchor's process and shown on its `-stt` or `-embed` shadow slot. */
const SHADOW_ROLES = [
  { cap: 'asr' as const, suffix: 'stt', catCaps: ['stt'], route: '/v1/audio' },
  { cap: 'embed' as const, suffix: 'embed', catCaps: ['embed'], route: '/v1/embeddings' },
]
const roleLabel = (cap: FlmCap): string => (cap === 'chat' ? COPY.label.npuRoleChat : cap === 'asr' ? COPY.label.speechToText : COPY.label.embeddings)

export const FLM_CATALOGUE_ROUTE = '/api/slots/flm/models'

interface AnchorConfig {
  npu?: Record<string, unknown> | null
  model?: { default?: unknown } | null
  profile?: string | null
}

function CreateFlm() {
  const slotsQ = useAreaQuery<unknown[]>(['slots'], ROUTES.slots)
  const create = useAreaMutation<Record<string, unknown>>('POST', () => ROUTES.slots, { invalidate: [['slots'], ['npu-occupancy']] })
  const taken = new Set((slotsQ.status === 'ok' && Array.isArray(slotsQ.data) ? slotsQ.data : []).map((s) => String((s as { name?: unknown })?.name ?? '')))
  // `npu` is a reserved Slots tab name, so the fallback is flm-npu, then flm-npu-2 and on.
  let name = 'flm'
  for (let i = 1; taken.has(name); i += 1) name = i === 1 ? 'flm-npu' : `flm-npu-${i}`
  return (
    <section className="slots-lane" data-testid="flm-lane" aria-label={COPY.label.npuFlm}>
      <h3 className="slots-lane-title">{COPY.label.npuFlm} <span>{COPY.label.npuFlmSub}</span></h3>
      <p className="slots-note">{say('npuNoFlm')}</p>
      <div>
        <Button variant="primary" size="sm" icon="plus" pending={create.pending} onClick={() => void create.run({ name, type: 'llm', runtime: 'container', device: 'npu', profile: 'flm' }).catch(() => toast(say('npuCreateFlmFailed')))}>
          {COPY.action.npuCreateFlm}
        </Button>
      </div>
    </section>
  )
}

export function FlmLane({ slots, onOpenSlot }: { slots: readonly NpuSlot[]; onOpenSlot(name: string): void }) {
  const anchor = flmAnchor(slots)
  return anchor ? <FlmLaneBody anchor={anchor} onOpenSlot={onOpenSlot} /> : <CreateFlm />
}

function FlmLaneBody({ anchor, onOpenSlot }: { anchor: NpuSlot; onOpenSlot(name: string): void }) {
  const qc = useQueryClient()
  const cfgQ = useAreaQuery<AnchorConfig>(['slots', 'config', anchor.name], ROUTES.config(anchor.name))
  const catQ = useAreaQuery<FlmCatalog>(['flm-catalogue'], FLM_CATALOGUE_ROUTE, { select: normalizeFlmCatalog })
  const edit = useAreaMutation<{ name: string; body: Record<string, unknown> }>('PUT', (b) => ROUTES.config(b.name), { invalidate: [['slots', 'config']], body: (b) => b.body })
  const stop = useAreaMutation<{ name: string }>('POST', (b) => ROUTES.unload(b.name), { invalidate: [['slots'], ['npu-occupancy']] })
  const start = useNpuStart()

  const cfg = cfgQ.status === 'ok' ? cfgQ.data : undefined
  const cfgReady = cfg !== undefined
  const saved = useMemo(() => savedFlm(cfg, { npu: anchor.npu, model_id: anchor.model }), [cfg, anchor.npu, anchor.model])
  const catalog = catQ.status === 'ok' ? catQ.data : undefined
  const [busy, setBusy] = useState<null | 'pulling' | 'writing'>(null)
  const [pull, setPull] = useState<{ tag: string; progress: PullProgress | null } | null>(null)
  const [err, setErr] = useState<string | null>(null)
  const [ask, setAsk] = useState<FlmPlan | null>(null)
  // The config fingerprint as it was before our last write. The controls stay locked until the refetched
  // config differs from it, so the next change is planned against what was just saved.
  const [awaitFp, setAwaitFp] = useState<string | null>(null)

  const fp = cfgFingerprint(cfg)
  const fpNow = useRef(fp)
  fpNow.current = fp
  const mounted = useRef(true)
  useEffect(() => () => { mounted.current = false }, [])

  useEffect(() => {
    if (awaitFp === null) return undefined
    if (cfgReady && fp !== awaitFp) {
      setAwaitFp(null)
      return undefined
    }
    // A refetch that never lands (or lands unchanged) must not lock the lane for good.
    const t = setTimeout(() => setAwaitFp(null), AWAIT_CFG_MS)
    return () => clearTimeout(t)
  }, [awaitFp, fp, cfgReady])

  const installed = (tag: string): boolean => {
    const row = (catalog?.models ?? []).find((m) => m.model === tag)
    return !row || row.installed !== false
  }
  const up = lanePhase(anchor) !== 'off'
  const phase = lanePhase(anchor)

  // One config write, then what the plan says to do with the process.
  const apply = async (plan: FlmPlan) => {
    if (busy) return
    setErr(null)
    const tag = plan.next.chatModel
    try {
      if (tag && !installed(tag)) {
        setBusy('pulling')
        setPull({ tag, progress: null })
        const fpAtPull = fpNow.current
        await pullAndWait(tag, (progress) => setPull({ tag, progress }), () => !mounted.current || fpNow.current !== fpAtPull)
          .catch((e: unknown) => { throw fpNow.current !== fpAtPull ? new Error(DRIFT) : e })
        if (fpNow.current !== fpAtPull) throw new Error(DRIFT)
        void qc.invalidateQueries({ queryKey: ['flm-catalogue'] })
      }
      setBusy('writing')
      const fpBefore = fpNow.current
      await edit.run({ name: anchor.name, body: draftBody(plan.next, saved) })
      setAwaitFp(fpBefore)
      if (plan.after === 'restart') await start.run(anchor.name, 'restart').catch((e: unknown) => toast(e instanceof Error ? e.message : say('restartFailed')))
      else if (plan.after === 'start') await start.run(anchor.name, 'load').catch((e: unknown) => toast(e instanceof Error ? e.message : say('loadFailed')))
      else if (plan.after === 'stop') await stop.run({ name: anchor.name }).catch(() => toast(say('unloadFailed')))
      else if (!up) toast(say('npuSavedLater'))
    } catch (e) {
      if (e instanceof Error && e.message === DRIFT) toast(say('npuDrift'))
      else setErr(e instanceof Error ? e.message : say('npuApplyFailed'))
    } finally {
      setPull(null)
      setBusy(null)
    }
  }

  // A plan with a confirm waits for the operator; one without applies at once.
  const run = (plan: FlmPlan | null) => {
    if (!plan) return
    if (plan.confirm) setAsk(plan)
    else void apply(plan)
  }
  const locked = busy !== null || !cfgReady || awaitFp !== null
  const toggle = (cap: FlmCap) => run(planRoleToggle(saved, cap, up))
  const pickChat = (id: string) => run(planModelPick(saved, id, installed(id), up))
  const startOrWarn = (kind: 'load' | 'restart') => start.run(anchor.name, kind).catch((e: unknown) => toast(e instanceof Error ? `${anchor.name}: ${e.message}` : say(kind === 'load' ? 'loadFailed' : 'restartFailed')))

  const readout = laneReadout(anchor)
  const profile = cfg?.profile ? String(cfg.profile) : 'flm'
  const roleNote = (on: boolean): string => (!on ? say('npuRoleOff') : up ? say('npuRoleServed') : say('npuRoleStarts'))
  const groups = flmPickerOptions(catalog?.models, 'chat', saved.chatModel)
  const pickerOptions = [
    ...(saved.chatModel ? [] : [{ value: '', label: COPY.label.pickModel }]),
    ...[...groups.installed, ...groups.download].map((o) => ({
      value: o.id,
      label: [o.id, formatFlmSize(o.sizeBytes), o.installed ? null : COPY.label.npuDownloadWord].filter(Boolean).join(' · '),
    })),
  ]
  const chatMark = roleMark(anchor, saved.chat)

  return (
    <section className="slots-lane" data-testid="flm-lane" aria-label={COPY.label.npuFlm}>
      <header className="slots-lane-head">
        <h3 className="slots-lane-title">{COPY.label.npuFlm} <span>{COPY.label.npuFlmSub}{anchor.port ? ` · :${anchor.port}` : ''}</span></h3>
        <StateMark {...laneMark(anchor)} />
        <LaneControls slot={anchor} onStart={() => void startOrWarn('load')} onStop={() => void stop.run({ name: anchor.name }).catch(() => toast(say('unloadFailed')))} onRestart={() => void startOrWarn('restart')} onEdit={() => onOpenSlot(anchor.name)} />
      </header>
      <p className="slots-note">{say('npuFlmHint')}</p>
      <div className="slots-roles">
        <div className={`slots-role${saved.chat ? '' : ' is-off'}`} data-testid="flm-row-chat">
          <div className="slots-role-head">
            <StateMark {...chatMark} />
            <b>{anchor.name}</b>
            <span>{COPY.label.npuRoleChat}</span>
            <span className="slots-role-gap" />
            <Switch checked={saved.chat} label={COPY.label.npuRoleChat} disabled={locked} onChange={() => toggle('chat')} />
          </div>
          <Select label={COPY.label.npuChatModel} value={saved.chatModel ?? ''} options={pickerOptions} onChange={(v) => { if (v) pickChat(v) }} />
          {busy === 'pulling' && pull ? (
            <div className="slots-role-pull" data-testid="flm-pull-progress">
              <progress max={100} value={pull.progress?.pct != null ? Math.round(pull.progress.pct) : undefined} aria-label={pull.tag} />
              <span>{`${COPY.label.downloadingWord} ${pull.tag}${pull.progress?.pct != null ? ` · ${Math.round(pull.progress.pct)}%` : ''}`}</span>
            </div>
          ) : null}
          <p className="slots-role-note" data-testid="flm-mx-chat">{saved.chat && up ? (readout ?? COPY.label.dash) : roleNote(saved.chat)}</p>
          <p className="slots-role-note">{profile}</p>
        </div>
        {SHADOW_ROLES.map((r) => {
          const enabled = capEnabled(saved, r.cap)
          // A role needs the chat model's process: with no model it reads off whatever [npu] says.
          const on = saved[r.cap] && enabled
          return (
            <div className={`slots-role${on ? '' : ' is-off'}`} key={r.cap} data-testid={`flm-row-${r.cap}`}>
              <div className="slots-role-head">
                <StateMark {...roleMark(anchor, on)} />
                <b>{`${anchor.name}-${r.suffix}`}</b>
                <span>{roleLabel(r.cap)}</span>
                <span className="slots-role-gap" />
                <Switch checked={on} label={enabled ? roleLabel(r.cap) : say('npuPickChatFirst')} disabled={locked || !enabled} onChange={() => toggle(r.cap)} />
              </div>
              <p className="slots-role-note">{`${bundledFlmModel(catalog, r.catCaps) ?? COPY.label.dash} · ${COPY.label.npuBundled}`}</p>
              <p className="slots-role-note">{`${r.route} · ${roleNote(on)}`}</p>
            </div>
          )
        })}
      </div>
      {err ? <p className="slots-lane-err" role="alert" data-testid="flm-error">{err}</p> : null}
      {ask?.confirm ? (
        <ConfirmModal
          open
          title={ask.confirm.title}
          purpose={ask.confirm.body}
          confirmLabel={ask.confirm.confirmLabel}
          onClose={() => setAsk(null)}
          onConfirm={async () => { void apply(ask) }}
        >
          <p className="slots-note">{ask.confirm.destructive ? COPY.tip.npuInFlight : COPY.tip.npuNothingChanges}</p>
        </ConfirmModal>
      ) : null}
      {start.dialog}
    </section>
  )
}
