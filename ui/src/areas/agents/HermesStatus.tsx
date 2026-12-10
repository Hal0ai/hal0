import { useHermesOverview, type DegradedReason } from '../../api/v2/agents'
import { Button, Chip, CopyButton } from '../../ui'
import { COPY, fill } from './copy'
import { phaseWord, reasonLabel, TOP_REASONS } from './phase'

export interface HermesStatusProps {
  /** The approvals mode to re-apply on a drift; null when it is not known. */
  mode: string | null
  restartGateway: () => void
  resync: (mode: string) => void
  busy?: boolean
}

/** One control per fix, never offered twice (1.9 FixControl): a shared fix shows on its first reason only. */
function Fix({ r, mode, restartGateway, resync, busy }: { r: DegradedReason } & HermesStatusProps) {
  switch (r.fix) {
    case 'restart_gateway':
      return <Button variant="ghost" size="sm" icon="link" pending={busy} onClick={restartGateway}>{String(COPY.tip.restartGateway)}</Button>
    case 'resync_approvals':
      return mode ? (
        <Button variant="ghost" size="sm" icon="refresh" pending={busy} tip={fill(String(COPY.text.resyncTip), { mode })} onClick={() => resync(mode)}>
          {String(COPY.action.resync)}
        </Button>
      ) : null
    case 'cli':
      return r.command ? (
        <span className="agents-fixcmd"><code>{r.command}</code><CopyButton value={r.command} label={String(COPY.action.copy)} /></span>
      ) : null
    default:
      return null
  }
}

/** The service's status word, why it is degraded, and the not-installed pane. */
export function HermesStatus(props: HermesStatusProps) {
  const q = useHermesOverview()
  if (q.status !== 'ok') return null
  const o = q.data
  if (o.installed === false || o.phase === 'not_installed') {
    const pin = o.pin?.ref && o.pin.ref !== 'unknown' ? o.pin.ref : null
    const cmd = o.commands?.install ?? ''
    return (
      <div className="agents-status" data-phase="not_installed">
        <p className="agents-note">{pin ? fill(String(COPY.text.notInstalled), { pin }) : String(COPY.text.notInstalledNoPin)}</p>
        {cmd ? <span className="agents-fixcmd" data-testid="agent-action-copy-install"><code>{cmd}</code><CopyButton value={cmd} label={String(COPY.action.copyInstall)} /></span> : null}
      </div>
    )
  }
  const { word, tone } = phaseWord(o.phase)
  const reasons = o.degraded ?? []
  const top = reasons.slice(0, TOP_REASONS)
  const more = reasons.length - top.length
  const seen = new Set<string>()
  return (
    <div className="agents-status" data-phase={o.phase}>
      <Chip tone={tone === 'live' || tone === 'idle' ? undefined : tone}>{fill(String(COPY.text.phaseLabel), { phase: word })}</Chip>
      <Chip>{fill(String(COPY.text.chipApprovals), { mode: o.approvals?.effective ?? props.mode ?? '—' })}</Chip>
      <Chip tone={o.provision?.terminal_tool === 'on' ? 'ok' : undefined}>{fill(String(COPY.text.chipTerminal), { state: o.provision?.terminal_tool ?? '—' })}</Chip>
      {top.map((r, i) => {
        const key = r.fix === 'cli' ? `cli:${r.command ?? ''}` : String(r.fix ?? '')
        const repeat = seen.has(key)
        seen.add(key)
        return (
          <div className="agents-reason" key={i} data-reason={r.reason}>
            <span>{reasonLabel(r.reason)}</span>
            {r.detail ? <span className="agents-note" title={r.detail}>{r.detail}</span> : null}
            {repeat ? null : <Fix r={r} {...props} />}
          </div>
        )
      })}
      {more > 0 ? <p className="agents-note">{fill(String(COPY.text.moreReasons), { count: String(more) })}</p> : null}
    </div>
  )
}
