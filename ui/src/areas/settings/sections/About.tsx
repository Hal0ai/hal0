import { useHardware } from '../../../api/hooks/useHardware'
import { useUpdateState } from '../../../api/hooks/useUpdates'
import { Button, Card, copyWithToast } from '../../../ui'
import { COPY } from '../copy'
import { Row } from '../Row'

const DOCS = 'https://github.com/hal0ai/hal0#readme'
const LICENCE = 'Apache-2.0'

/** About: what this box runs, the licence, and a way to copy the details for a report. */
export function About() {
  const state = useUpdateState()
  const hardware = useHardware()
  const version = state.data?.hal0?.current ?? ''
  const channel = state.data?.hal0?.channel ?? ''
  const hw = hardware.data

  // Version, channel and platform only. No key, secret, address or name goes in.
  const details = [
    `hal0 ${version}`,
    channel ? `channel ${channel}` : '',
    hw?.distro ? `os ${hw.distro}` : '',
    hw?.kernel ? `kernel ${hw.kernel}` : '',
  ]
    .filter(Boolean)
    .join('\n')

  return (
    <Card title={COPY.label.hal0}>
      <Row id="se-version" label={COPY.label.version} desc={COPY.tip.version}>
        <span className="se-mono">{version}</span>
        {channel ? <span className="se-mono"> {channel}</span> : null}
      </Row>
      <Row id="se-licence" label={COPY.label.licence} desc={COPY.tip.licence}>
        <span className="se-mono">{LICENCE}</span>
      </Row>
      <Row id="se-telemetry" label={COPY.label.telemetry} desc={COPY.tip.telemetry}>
        <span>{COPY.label.off}</span>
      </Row>
      <Row id="se-docs" label={COPY.label.docs} desc={COPY.tip.docs}>
        <a href={DOCS} target="_blank" rel="noreferrer">
          {COPY.label.docs}
        </a>
      </Row>
      <Row id="se-report" label={COPY.label.report} desc={COPY.tip.report}>
        <a href={`${DOCS.replace('#readme', '')}/issues/new`} target="_blank" rel="noreferrer">
          {COPY.label.report}
        </a>
      </Row>
      <span id="seAbout">
        <Button variant="ghost" size="sm" icon="copy" onClick={() => void copyWithToast(details)}>
          {COPY.action.copy}
        </Button>
      </span>
    </Card>
  )
}
