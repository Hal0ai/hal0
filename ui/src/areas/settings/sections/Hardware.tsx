import { useState } from 'react'
import { useQueryClient } from '@tanstack/react-query'
import { useHardware } from '../../../api/hooks/useHardware'
import { Banner, Button, Card, Chip, EmptyState, Icon, StateMark, type IconName, type Tone } from '../../../ui'
import { backendLabel, bytes } from '../../../ui'
import { COPY, text } from '../copy'
import { request } from '../request'
import { useRoute, type Route } from '../../../app/route'
import { Row } from '../Row'
import { fill } from '../pending'

function DeviceCard({ id, icon, title, tone, facts, chips }: {
  id: string
  icon: IconName
  title: string
  tone: Tone
  facts: string[]
  chips: string[]
}) {
  return (
    <div className="se-hwc" data-device={id}>
      <div className="t">
        <Icon name={icon} />
        <b>{title}</b>
        <span className="se-mk"><StateMark tone={tone} tip={tone === 'ok' ? COPY.state.ok : COPY.state.warn} /></span>
      </div>
      {facts.filter(Boolean).map((f) => (
        <div className="n" key={f}>{f}</div>
      ))}
      {chips.length ? (
        <div className="can">
          {chips.map((c) => (
            <Chip key={c}><span className="se-mk"><StateMark tone={tone} tip={COPY.state.ok} /></span>{c}</Chip>
          ))}
        </div>
      ) : null}
    </div>
  )
}

const GB = 1024 * 1024 * 1024

/** Hardware: what this box can run models on, and a scan that looks again. */
export function Hardware() {
  const [, go] = useRoute()
  const hw = useHardware()
  const qc = useQueryClient()
  const [scanning, setScanning] = useState(false)
  const [error, setError] = useState<string | null>(null)

  const rescan = async () => {
    setScanning(true)
    setError(null)
    try {
      await request('/api/hardware/probe', { method: 'POST' })
      await qc.invalidateQueries({ queryKey: ['hardware'] })
    } catch (e) {
      setError(e instanceof Error && e.message ? e.message : text('failed'))
    } finally {
      setScanning(false)
    }
  }

  const d = hw.data
  // The pool models load into: GTT on a shared-memory part, else the unified figure.
  const gpuPoolMb = d?.gttTotalMb || d?.unifiedMb || 0
  const gpuName = d?.gpuDisplayName || d?.gpu || ''
  const gpuUsable = Boolean(d?.vulkanCapable || d?.computeCapable)
  const gpuChips: string[] = []
  if (d?.vulkanCapable) gpuChips.push(backendLabel('llama-server', 'vulkan'))
  if (d?.computeCapable) gpuChips.push(backendLabel('llama-server', 'rocm'))
  const cpuFacts = [d?.cpu, d?.cores].filter(Boolean).join(' · ')
  const ramBytes = (d?.ram.total ?? 0) * GB
  const shared = d?.memoryKind === 'unified'

  return (
    <>
      <div className="se-hw" id="se-devices" tabIndex={-1}>
        {!d ? (
          <EmptyState title={text('noDevices')} />
        ) : (
          <>
            {gpuName ? (
              <DeviceCard icon="chip" title={COPY.label.gpu} tone={gpuUsable ? 'ok' : 'warn'} id="gpu"
                facts={[gpuName, gpuPoolMb ? fill(text('gpuPool'), { size: bytes(gpuPoolMb * 1024 * 1024) }) : '']} chips={gpuChips} />
            ) : null}
            {d.npu.present ? (
              <DeviceCard icon="activity" title={COPY.label.npu} tone="ok" id="npu"
                facts={[d.npu.name]} chips={[backendLabel('flm', 'npu')]} />
            ) : null}
            <DeviceCard icon="chip" title={COPY.label.cpu} tone="ok" id="cpu" facts={[cpuFacts]} chips={[backendLabel('llama-server', 'cpu')]} />
            {ramBytes ? (
              <DeviceCard icon="memory" title={COPY.label.memory} tone="ok" id="memory"
                facts={[fill(text(shared ? 'memShared' : 'memSystem'), { size: bytes(ramBytes) })]} chips={[]} />
            ) : null}
          </>
        )}
      </div>

      <Card>
        <Row id="se-runs" label={text('runsRow')} desc={text('runsDesc')}>
          <Button variant="ghost" size="sm" icon="right" onClick={() => go({ area: 'slots', params: {} } as Route)}>
            {text('runsGo')}
          </Button>
        </Row>
        <Row id="se-scan" label={COPY.label.scan} desc={COPY.tip.scan}>
          <Button variant="ghost" size="sm" icon="refresh" pending={scanning} disabled={scanning} onClick={() => void rescan()}>
            {COPY.action.scan}
          </Button>
        </Row>
        {error ? <Banner tone="err" title={error} /> : null}
      </Card>
    </>
  )
}
