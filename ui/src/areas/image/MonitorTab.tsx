import { Banner, toast, Card, EmptyState, IconButton, KeyValue, StateMark, Unavailable, type Tone } from '../../ui'
import { COPY } from './copy'
import { pageState, useCancelRender, useLogs, useRestart, useStatus, type Action, type ComfyStatus, type PageState } from './api'

const WORD: Record<PageState, string> = { down: COPY.label.stopped, starting: COPY.label.starting, idle: COPY.label.idle, rendering: COPY.label.running, waiting: COPY.label.rendersWaiting }
const REASON: Record<PageState, string> = { down: String(COPY.text.reasonDown), starting: String(COPY.text.reasonStarting), idle: String(COPY.text.reasonIdle), rendering: String(COPY.text.reasonRendering), waiting: String(COPY.text.reasonWaiting) }
const TONE: Record<PageState, Tone> = { down: 'err', starting: 'warn', idle: 'idle', rendering: 'live', waiting: 'warn' }

const attempt = (fn: Action, failed: string) => () => void Promise.resolve(fn()).catch(() => toast(failed))

export function HandOver({ s }: { s: ComfyStatus }) {
  const paused = s.arbiter?.saved_llm_slots ?? []
  if (s.mode !== 'generation' || paused.length === 0) return null
  return (
    <Banner tone="info" title={`${COPY.label.paused}: ${paused.join(', ')}`} tip={String(COPY.text.handover)} />
  )
}

export function MonitorTab() {
  const status = useStatus()
  const logs = useLogs()
  const cancel = useCancelRender()
  const restart = useRestart()
  if (status.status === 'loading') return null
  if (status.status === 'unavailable') return <Unavailable reason={status.reason} retry={status.retry} />
  const s = status.data
  const state = pageState(s)
  const p = s.progress
  return (
    <div className="im-monitor">
      <HandOver s={s} />
      <Card
        title={COPY.label.engine}
        actions={
          <>
            <IconButton icon="stop" label={COPY.tip.cancel} pending={cancel.pending} disabledReason={state === 'down' ? REASON.down : s.queue.running + s.queue.pending === 0 ? String(COPY.text.noRender) : undefined} onClick={attempt(() => cancel.run(), String(COPY.text.cancelFailed))} />
            <IconButton icon="refresh" label={COPY.tip.restart} pending={restart.pending} onClick={attempt(() => restart.run(), String(COPY.text.restartFailed))} />
            {s.endpoint ? (
              <a className="im-open" href={`${window.location.protocol}//${window.location.hostname}${s.endpoint}`} target="_blank" rel="noreferrer" aria-label={COPY.tip.editor} data-tip={COPY.tip.editor}>
                {COPY.label.editor}
              </a>
            ) : null}
          </>
        }
      >
        <KeyValue
          rows={[
            { label: COPY.label.engine, value: (
                <span className="im-engine">
                  <StateMark tone={TONE[state]} tip={COPY.state[state]} />
                  <span>{`${WORD[state]}. ${REASON[state]}`}</span>
                </span>
              ),
            },
            { label: COPY.label.running, value: String(s.queue.running) },
            { label: COPY.label.waiting, value: String(s.queue.pending) },
            ...(p ? [{ label: COPY.label.model, value: p.model ?? '' }, { label: COPY.label.step, value: `${p.step ?? 0}/${p.total ?? 0}` }, { label: COPY.label.elapsed, value: `${p.elapsed_s ?? 0}s` }] : []),
            ...(s.util != null ? [{ label: COPY.label.gpu, value: `${s.util}%` }] : []),
            ...(s.temp != null ? [{ label: COPY.label.temp, value: `${s.temp}°` }] : []),
          ]}
        />
      </Card>
      <Card title={COPY.label.logs}>
        {logs.status === 'ok' && logs.data.length > 0 ? <pre className="im-logs">{logs.data.join('\n')}</pre> : <EmptyState title={String(COPY.text.noLogs)} />}
      </Card>
    </div>
  )
}
