import { useState } from 'react'
import { useRoute } from '../../app/route'
import { Banner, Button, Card, EmptyState, Field, Select, TextInput, Unavailable, toast } from '../../ui'
import { COPY } from './copy'
import { HandOver } from './MonitorTab'
import { canGenerate, useCatalog, useFit, useGenerate, useStatus } from './api'

export function GenerateTab() {
  const [, nav] = useRoute()
  const catalog = useCatalog(false)
  const status = useStatus()
  const generate = useGenerate()
  const [picked, setPicked] = useState('')
  const [prompt, setPrompt] = useState('')
  const [sizeAt, setSizeAt] = useState('')
  const [shown, setShown] = useState<string | null>(null)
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
      .then((out) => setShown(out.data[0]?.url ?? null))
      .catch(() => toast(String(COPY.text.generateFailed)))
  return (
    <div className="im-monitor">
      {status.status === 'ok' ? <HandOver s={status.data} /> : null}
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
