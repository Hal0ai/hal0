import { useState } from 'react'
import { useModels } from '../../../api/hooks/useModels'
import { useSettings, useSettingsUpdate, useModelStore, useModelStoreMigrate, useModelStoreSet, type MigrationPlan } from '../../../api/hooks/useSettings'
import { Banner, Button, Card, Meter, Modal, Select, toast } from '../../../ui'
import { bytes } from '../../../ui'
import { COPY, text } from '../copy'
import { ApplyMark, useApplyClass } from '../apply-class'
import { fill, useSetting } from '../pending'
import { Row } from '../Row'

const EVENT_DAYS = [30, 90, 180, 365]

type KindKey = 'text' | 'image' | 'voice' | 'embed'
const KIND_OF: Record<string, KindKey> = { llm: 'text', image: 'image', transcription: 'voice', tts: 'voice', embedding: 'embed', reranking: 'embed' }
const kindLabel: Record<KindKey, string> = { text: COPY.label.kindText, image: COPY.label.kindImage, voice: COPY.label.kindVoice, embed: COPY.label.kindEmbed }
const KIND_ORDER: KindKey[] = ['text', 'image', 'voice', 'embed']

interface StoreRow {
  path: string
  size: number
  free: number
  current: boolean
}

type Step = 'pick' | 'dry'

/** Storage: where the models live, how much room is left, and the move between folders. */
export function Storage() {
  const store = useModelStore()
  const setStore = useModelStoreSet()
  const migrate = useModelStoreMigrate()
  const [step, setStep] = useState<Step | null>(null)
  const [target, setTarget] = useState('')
  const [plan, setPlan] = useState<MigrationPlan | null>(null)
  const [error, setError] = useState<string | null>(null)
  const [busy, setBusy] = useState(false)

  const settings = useSettings()
  const update = useSettingsUpdate()
  const eventsClass = useApplyClass('activity.retention_days')
  const saved = Number((settings.data?.activity as { retention_days?: number } | undefined)?.retention_days ?? 30)
  const events = useSetting<number>(
    { key: 'activity.retention_days', section: COPY.label.storage, label: COPY.label.events, saved, applyClass: eventsClass.applyClass, service: eventsClass.service },
    async (v) => {
      await update.mutateAsync({ activity: { retention_days: v } })
    },
  )
  const models = useModels()
  const kinds = KIND_ORDER.map((k) => {
    const mine = (models.data ?? []).filter((m) => m.installed && KIND_OF[m.type] === k)
    return { key: k, count: mine.length, size: mine.reduce((n, m) => n + Number((m as { size_bytes?: number }).size_bytes ?? 0), 0) }
  }).filter((k) => k.count > 0)
  const state = store.data
  const current = state?.current_state
  const rows: StoreRow[] = [
    ...(current ? [{ path: current.path, size: current.size_bytes, free: current.free_bytes, current: true }] : []),
    ...(state?.suggestions ?? [])
      .filter((s) => !s.is_current)
      .map((s) => ({ path: s.path, size: s.size_bytes, free: s.free_bytes, current: false })),
  ]

  const usage = [
    { key: 'models', lane: 'code', label: COPY.label.models, value: current?.size_bytes ?? 0 },
    { key: 'free', lane: undefined, label: COPY.label.freeSpace, value: current?.free_bytes ?? 0 },
  ]
  const usageTotal = Math.max(1, usage.reduce((n, u) => n + u.value, 0))
  const freeAt = (path: string): number | null => {
    const hit = rows.find((r) => r.path === path)
    return hit ? hit.free : null
  }
  const needed = plan?.size_bytes ?? 0
  const free = plan ? freeAt(plan.target) : null
  const short = free !== null && plan && !plan.same_filesystem ? Math.max(0, needed - free) : 0

  const check = async (path: string) => {
    setBusy(true)
    setError(null)
    try {
      const out = await setStore.mutateAsync({ path })
      if (out.status === 'needs_migration') {
        setPlan(out.plan)
        setStep('dry')
      } else {
        setStep(null)
        const n = out.migration?.moved?.length ?? 0
        toast(`Storage set → ${path}${n ? ` · moved ${n} model(s)` : ''}`)
      }
    } catch (e) {
      const why = e instanceof Error && e.message ? e.message : text('failed')
      setError(why)
      toast(`Save failed — ${why}`)
    } finally {
      setBusy(false)
    }
  }

  const go = async () => {
    setBusy(true)
    setError(null)
    try {
      const path = plan?.target ?? target
      const out = await migrate.mutateAsync({ path })
      setStep(null)
      setPlan(null)
      toast(`Moved ${out.status === 'ok' ? (out.migration?.moved?.length ?? 0) : 0} model(s) → ${path}`)
    } catch (e) {
      const why = e instanceof Error && e.message ? e.message : text('failed')
      setError(why)
      toast(`Move failed — ${why}`)
    } finally {
      setBusy(false)
    }
  }

  return (
    <>
      <Card title={COPY.label.modelFolder}>
        <Row id="se-folder" label={text('folderRow')} desc={current?.path ?? ''}>
          <Button variant="ghost" size="sm" icon="folder" onClick={() => setStep('pick')}>
            {COPY.action.move}
          </Button>
        </Row>
      </Card>

      <Card title={COPY.label.space} tip={COPY.tip.space}>
        <div id="se-space">
          <Meter
            parts={usage.map((u) => ({ key: u.key, value: u.value, tone: u.key === 'free' ? 'idle' : 'ok', tip: u.label, lane: u.lane }))}
            total={usageTotal}
          />
          <div className="se-legend">
            {usage.map((u) => (
              <span key={u.key}>
                <i className={u.key === 'free' ? 'se-free' : undefined} data-lane={u.lane} />
                <em>{u.label}</em>
                <b>{bytes(u.value)}</b>
              </span>
            ))}
          </div>
          {kinds.length > 0 ? (
            <>
              <div className="se-sub">{COPY.label.modelsByKind}</div>
              {kinds.map((k) => (
                <div className="se-kind" key={k.key}>
                  <span>{kindLabel[k.key]}</span>
                  <small>{k.count === 1 ? text('modelCountOne') : fill(text('modelCount'), { n: k.count })}</small>
                  <small>{bytes(k.size)}</small>
                </div>
              ))}
            </>
          ) : null}
        </div>
      </Card>

      <Card title={COPY.label.retention} tip={COPY.tip.retention}>
        <Row id="se-events" label={COPY.label.events} desc={COPY.tip.events} mark={<ApplyMark info={eventsClass} />}>
          <Select
            label={COPY.label.events}
            value={String(events.value)}
            options={EVENT_DAYS.map((d) => ({ value: String(d), label: fill(text('days'), { n: d }) }))}
            onChange={(v) => void events.set(Number(v))}
          />
        </Row>
      </Card>

      <Modal
        title={text('moveTitle')}
        open={step !== null}
        onClose={() => setStep(null)}
        footer={
          step === 'pick' ? (
            <>
              <Button variant="ghost" onClick={() => setStep(null)}>
                {COPY.action.cancel}
              </Button>
              <Button variant="primary" pending={busy} disabled={target === ''} onClick={() => void check(target)}>
                {COPY.action.check}
              </Button>
            </>
          ) : (
            <>
              <Button variant="ghost" onClick={() => setStep('pick')}>
                {COPY.action.back}
              </Button>
              <Button variant="primary" pending={busy} disabled={short > 0} onClick={() => void go()}>
                {COPY.action.move}
              </Button>
            </>
          )
        }
      >
        {error ? <Banner tone="err" title={error} /> : null}
        {step === 'pick' ? (
          <div className="se-opts" role="radiogroup" aria-label={COPY.label.modelFolder}>
            {rows.filter((r) => !r.current).map((r) => (
              <button
                key={r.path}
                type="button"
                role="radio"
                aria-checked={target === r.path}
                className="se-opt"
                onClick={() => setTarget(r.path)}
              >
                <span className="se-opt-text">
                  <b>{r.path}</b>
                  <span>{bytes(r.free)}</span>
                </span>
              </button>
            ))}
          </div>
        ) : (
          <div className="se-opts">
            {plan ? (
              <p className="se-move-line">
                {fill(text('moveWill'), { n: plan.files_count, size: bytes(plan.size_bytes), source: plan.source ?? "", target: plan.target })}{' '}
                {plan.same_filesystem ? text('moveSameFs') : text('moveCrossFs')} {text('moveSafe')}
              </p>
            ) : null}
            <div className="se-opt">
              <span className="se-opt-text">
                <b>{COPY.label.files}</b>
                <span>{plan?.files_count ?? 0}</span>
              </span>
            </div>
            <div className="se-opt">
              <span className="se-opt-text">
                <b>{COPY.label.size}</b>
                <span>{bytes(needed)}</span>
              </span>
            </div>
            {short > 0 ? (
              <Banner tone="err" title={text('doesNotFit').replace('{short}', bytes(short))} />
            ) : (
              <Banner tone="ok" title={text('fits')} />
            )}
          </div>
        )}
      </Modal>
    </>
  )
}
