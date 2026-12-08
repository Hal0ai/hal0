import { useState } from 'react'
import { useQueryClient } from '@tanstack/react-query'
import { useHardware } from '../../../api/hooks/useHardware'
import { Banner, Button, Card, EmptyState, ListGrid, StateMark, type Column } from '../../../ui'
import { backendLabel, bytes } from '../../../ui'
import { COPY, text } from '../copy'
import { request } from '../request'
import { useRoute, type Route } from '../../../app/route'
import { Row } from '../Row'

interface DeviceRow {
  id: string
  device: string
  backend: string
  memory: string
  tone: 'ok' | 'warn' | 'idle'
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

  const rows: DeviceRow[] = []
  // The pool models load into: GTT on a shared-memory part, else the unified figure.
  const gpuPoolMb = hw.data?.gttTotalMb || hw.data?.unifiedMb || 0
  const gpuName = hw.data?.gpuDisplayName || hw.data?.gpu || ''
  if (gpuName) {
    const usable = Boolean(hw.data?.vulkanCapable || hw.data?.computeCapable)
    rows.push({
      id: 'gpu',
      device: gpuName,
      backend: hw.data?.computeCapable ? backendLabel('llama-server', 'rocm') : backendLabel('llama-server', 'vulkan'),
      memory: gpuPoolMb ? bytes(gpuPoolMb * 1024 * 1024) : '–',
      tone: usable ? 'ok' : 'warn',
    })
  }
  if (hw.data?.npu.present) {
    rows.push({
      id: 'npu',
      device: hw.data.npu.name || COPY.label.npu,
      backend: backendLabel('flm', 'npu'),
      memory: '–',
      tone: 'ok',
    })
  }
  rows.push({
    id: 'cpu',
    device: hw.data?.cpu || COPY.label.cpu,
    backend: backendLabel('llama-server', 'cpu'),
    memory: bytes((hw.data?.ram.total ?? 0) * GB),
    tone: 'ok',
  })

  const columns: Column<DeviceRow>[] = [
    {
      key: 'state',
      header: '',
      kind: 'mark',
      cell: (r) => <StateMark tone={r.tone} tip={r.tone === 'ok' ? COPY.state.ok : r.tone === 'warn' ? COPY.state.warn : COPY.state.idle} />,
      phone: 'line',
    },
    { key: 'device', header: COPY.header.device, kind: 'text', cell: (r) => r.device, tip: (r) => r.device, phone: 'line' },
    { key: 'backend', header: COPY.header.backend, kind: 'text', cell: (r) => r.backend, tip: (r) => r.backend, phone: 1 },
    { key: 'memory', header: COPY.header.memory, kind: 'num', cell: (r) => r.memory, phone: 'drop' },
  ]

  return (
    <>
      <Card title={COPY.label.devices} tip={COPY.tip.devices}>
        <div id="se-devices" tabIndex={-1}>
          <ListGrid
            id="devices"
            columns={columns}
            groups={[{ key: 'devices', rows }]}
            rowKey={(r) => r.id}
            empty={<EmptyState title={text('noDevices')} />}
          />
        </div>
      </Card>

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
