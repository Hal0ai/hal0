import { useState } from 'react'
import { useRoute } from '../../app/route'
import { Hal0Error } from '../../api/client'
import { Banner, Button, Card, EmptyState, Field, Select, TextInput, Unavailable, toast } from '../../ui'
import { COPY } from './copy'
import { HandOver } from './MonitorTab'
import { canGenerate, type GateRefusal, useCatalog, useFit, useGenerate, useStatus } from './api'

const DISMISS_KEY = 'hal0.image.gateRefusalDismissedAt'
function readDismissed(): number {
  try {
    return Number(localStorage.getItem(DISMISS_KEY)) || 0
  } catch {
    return 0
  }
}
function dismiss(at: number): number {
  try {
    localStorage.setItem(DISMISS_KEY, String(at))
  } catch {
    /* private mode: the dismissal lasts until reload */
  }
  return at
}
const clock = (at: number): string => new Date(at * 1000).toTimeString().slice(0, 5)

export function GenerateTab() {
  const [, nav] = useRoute()
  const catalog = useCatalog(false)
  const status = useStatus()
  const generate = useGenerate()
  const [picked, setPicked] = useState('')
  const [prompt, setPrompt] = useState('')
  const [sizeAt, setSizeAt] = useState('')
  const [shown, setShown] = useState<string | null>(null)
  const [refused, setRefused] = useState<GateRefusal | null>(null)
  const [dismissed, setDismissed] = useState(readDismissed)
  const installed = catalog.status === 'ok' ? catalog.data.models.filter(canGenerate) : []
  const model = installed.find((m) => m.id === picked) ?? installed[0]
  const size = sizeAt || model?.sizes[0] || ''
  const fit = useFit(model?.id ?? '', size)
  if (catalog.status === 'loading') return null
  if (catalog.status === 'unavailable') return <Unavailable reason={catalog.reason} retry={catalog.retry} />
  if (catalog.data.engine?.available === false) return (
    <EmptyState
      title={[String(COPY.text.noEngine), catalog.data.engine.reason].filter(Boolean).join(' ')}
      action={<Button variant="primary" icon="play" disabled tip={String(COPY.text.noEngine)}>{COPY.action.generate}</Button>}
    />
  )
  if (!model) return (
      <EmptyState
        title={String(COPY.text.noInstalled)}
        action={
          <Button variant="ghost" onClick={() => nav({ area: 'image', tab: 'models', params: {} })}>
            {COPY.label.toModels}
          </Button>
        }
      />
    )
  const verdict = fit.status === 'ok' ? fit.data.fit : null
  const blocked = verdict?.verdict === 'wont_fit' ? (verdict.reason ?? COPY.label.wont_fit) : prompt.trim() === '' ? COPY.text.promptHint : undefined
  const go = () =>
    void generate
      .run({ model: model.id, prompt: prompt.trim(), size })
      .then((out) => {
        setRefused(null)
        setShown(out.data[0]?.url ?? null)
      })
      .catch((e: unknown) => {
        if (e instanceof Hal0Error && e.code === 'image.gate_refused') setRefused({ at: Date.now() / 1000, reason: e.message })
        else toast(String(COPY.text.generateFailed))
      })
  // The newer of the status's latest refusal and the one this render just got; a dismissed one stays hidden.
  const seen = status.status === 'ok' ? (status.data.gate_refusal ?? null) : null
  const refusal = refused && (!seen || refused.at >= seen.at) ? refused : seen
  const hide = refusal === null || refusal.at <= dismissed || (status.status === 'ok' && status.data.gate?.state === 'no_credential')
  return (
    <div className="im-monitor">
      {status.status === 'ok' ? <HandOver s={status.data} /> : null}
      {hide ? null : (
        <Banner
          tone="warn"
          title={`${COPY.text.gateRefused} (${clock(refusal.at)}): ${refusal.reason || COPY.text.gateRefusedNoReason}`}
          action={<Button variant="ghost" onClick={() => setDismissed(dismiss(refusal.at))}>{COPY.action.dismiss}</Button>}
        />
      )}
      <Card title={COPY.label.prompt}>
        <Field label={COPY.label.model}>
          <Select label={COPY.label.model} value={model.id} options={installed.map((m) => ({ value: m.id, label: m.label }))} onChange={(v) => { setPicked(v); setSizeAt('') }} />
        </Field>
        <Field label={COPY.label.sizeField}>
          <Select label={COPY.label.sizeField} value={size} options={model.sizes.map((s) => ({ value: s, label: s }))} onChange={setSizeAt} />
        </Field>
        <Field label={COPY.label.prompt}>
          <TextInput value={prompt} onChange={setPrompt} label={COPY.label.prompt} placeholder={String(COPY.text.promptHint)} />
        </Field>
        {verdict && verdict.verdict !== 'fits' ? <Banner tone={verdict.verdict === 'wont_fit' ? 'err' : 'warn'} title={verdict.reason ?? COPY.label.wont_fit} /> : null}
        {verdict && verdict.verdict === 'fits' && verdict.reason ? <Banner tone="info" title={verdict.reason} /> : null}
        <Button variant="primary" icon="play" pending={generate.pending} disabled={blocked !== undefined} onClick={go}>
          {COPY.action.generate}
        </Button>
      </Card>
      {shown ? (
        <Card title={COPY.label.result}>
          <img className="im-result" src={shown} alt={prompt} />
        </Card>
      ) : null}
    </div>
  )
}
