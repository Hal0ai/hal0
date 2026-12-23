import { useRef, useState } from 'react'
import { downloadFile } from '../../api/client'
import { ENDPOINTS } from '../../api/endpoints'
import { promptForRefusedAction } from '../../lib/queryClient'
import { Banner, Button, Switch } from '../../ui'
import './diagnostics.css'

export const BUNDLE_TEXT = {
  holds: 'One ZIP file to attach to a bug report. It holds:',
  parts: [
    'System facts: kernel, GPU, containers and services',
    'hal0 settings, slots and profiles, with keys and passwords masked',
    'Health checks and the current state of the slots',
  ],
  logs: 'Include logs',
  logsHint: 'The last 500 lines each from hal0, its agents and its slots, and the install log. Logs can quote what people and agents wrote.',
  check: 'It names this box, its addresses and its models. Look through it before you post it in public.',
  download: 'Download',
  building: 'Collecting. This can take a minute.',
  failed: 'The bundle could not be built.',
}

/** Builds the support bundle on the box and hands it to the browser. Logs are off until asked for. */
export function DiagnosticsBundle() {
  const [logs, setLogs] = useState(false)
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState<string | null>(null)
  const running = useRef(false)

  const download = async () => {
    if (running.current) return
    running.current = true
    setBusy(true)
    setError(null)
    try {
      await downloadFile(ENDPOINTS.doctorBundle, { logs }, 'hal0-diagnostics.zip')
    } catch (e) {
      promptForRefusedAction(e)
      setError(e instanceof Error && e.message ? e.message : BUNDLE_TEXT.failed)
    } finally {
      running.current = false
      setBusy(false)
    }
  }

  return (
    <div className="dx-bundle">
      <p>{BUNDLE_TEXT.holds}</p>
      <ul>
        {BUNDLE_TEXT.parts.map((p) => (
          <li key={p}>{p}</li>
        ))}
      </ul>
      <div className="dx-logs">
        <Switch checked={logs} label={BUNDLE_TEXT.logs} onChange={setLogs} disabled={busy} />
        <div>
          <b>{BUNDLE_TEXT.logs}</b>
          <p className="dx-note">{BUNDLE_TEXT.logsHint}</p>
        </div>
      </div>
      <p className="dx-note">{BUNDLE_TEXT.check}</p>
      <div className="dx-go">
        <Button variant="primary" icon="download" pending={busy} onClick={() => void download()}>
          {BUNDLE_TEXT.download}
        </Button>
        {busy ? <span className="dx-note">{BUNDLE_TEXT.building}</span> : null}
      </div>
      {error ? <Banner tone="err" title={error} /> : null}
    </div>
  )
}
