import { useHardware } from '../../../api/hooks/useHardware'
import { useSettings, useSettingsUpdate } from '../../../api/hooks/useSettings'
import { useUpdateState } from '../../../api/hooks/useUpdates'
import { Button, Card, Icon, Switch, copyWithToast } from '../../../ui'
import { useApplyClass } from '../apply-class'
import { COPY, text } from '../copy'
import { useSetting } from '../pending'
import { Row } from '../Row'

const REPO = 'https://github.com/hal0ai/hal0'
const DOCS = `${REPO}#readme`
const ISSUES = `${REPO}/issues/new`
const LICENCE = `${REPO}/blob/main/LICENSE`

/** About: what this box runs, the licence, help links, and the one telemetry switch. */
export function About() {
  const state = useUpdateState()
  const hardware = useHardware()
  const settings = useSettings()
  const update = useSettingsUpdate()
  const teleClass = useApplyClass('telemetry.enabled')
  const version = state.data?.hal0?.current ?? ''
  const channel = state.data?.hal0?.channel ?? ''
  const hw = hardware.data

  const savedTele = Boolean((settings.data?.telemetry as { enabled?: boolean } | undefined)?.enabled)
  const tele = useSetting<boolean>(
    { key: 'telemetry.enabled', section: COPY.label.about, label: text('sendUsage'), saved: savedTele, applyClass: teleClass.applyClass, service: teleClass.service },
    async (v) => {
      await update.mutateAsync({ telemetry: { enabled: v } })
    },
  )

  // Version, channel and platform only. No key, secret, address or name goes in.
  const details = [
    `hal0 ${version}`,
    channel ? `channel ${channel}` : '',
    hw?.distro ? `os ${hw.distro}` : '',
    hw?.kernel ? `kernel ${hw.kernel}` : '',
  ]
    .filter(Boolean)
    .join('\n')

  const link = (href: string, label: string) => (
    <a className="u-btn u-btn-ghost u-btn-sm se-link" href={href} target="_blank" rel="noreferrer">
      {label}
      <Icon name="link" />
    </a>
  )

  return (
    <>
      <Card title={COPY.label.hal0}>
        <Row id="se-version" label={COPY.label.version} desc={channel ? `${COPY.label.channel}: ${channel}` : undefined} tip={COPY.tip.version}>
          <span className="se-mono">{version}</span>
        </Row>
        <Row id="se-licence" label={COPY.label.licence} desc={COPY.tip.licence}>
          {link(LICENCE, text('licenceLink'))}
        </Row>
      </Card>
      <Card title={COPY.label.help}>
        <Row id="se-docs" label={COPY.label.docs} desc={COPY.tip.docs}>
          {link(DOCS, COPY.label.openDocs)}
        </Row>
        <Row id="se-report" label={COPY.label.report} desc={COPY.tip.report}>
          {link(ISSUES, COPY.label.report)}
        </Row>
        <Row id="seAbout" label={text('copyDetails')} desc={COPY.tip.copyDetails}>
          <Button variant="ghost" size="sm" icon="copy" onClick={() => void copyWithToast(details)}>
            {COPY.action.copy}
          </Button>
        </Row>
      </Card>
      <Card title={COPY.label.telemetry}>
        <Row id="se-telemetry" label={text('sendUsage')} desc={tele.error ?? COPY.tip.telemetry}>
          <Switch checked={tele.value} label={text('sendUsage')} pending={tele.busy} onChange={(v) => void tele.set(v)} />
        </Row>
      </Card>
    </>
  )
}
