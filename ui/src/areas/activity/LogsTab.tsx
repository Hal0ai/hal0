import { useEffect, useMemo, useRef, useState } from 'react'
import { useLogsHistorical, useLogsStream, useSlotLogsStream, type JournalEntry, type JournalLevel } from '../../api/hooks/useLogs'
import { useSlots } from '../../api/hooks/useSlots'
import { useRoute, type Route } from '../../app/route'
import { Button, Card, EmptyState, Select, StateMark, TextInput } from '../../ui'
import { COPY } from './copy'
import { buildLogExport, createLogBuffer, type LogLine } from './log-buffer'
import { withParam } from './params'
import { LOG_RANGES, lineInRange, logRange, shortTime } from './log-buffer'

export interface LogsTabProps {
  route: Route
  /** Opens the diagnostics modal; the footer offers it. */
  onDiagnostics?: () => void
}

/** How many lines the pane keeps. */
export const LOG_MAX = 500

const toLine = (e: JournalEntry): LogLine => ({
  ts: e.ts,
  level: e.level,
  source: e.source,
  text: e.msg,
})

export function LogsTab({ route, onDiagnostics }: LogsTabProps) {
  const [, go] = useRoute()
  const [follow, setFollow] = useState(true)
  const [wrap, setWrap] = useState(false)
  const logRef = useRef<HTMLDivElement>(null)
  const source = route.params.source ?? 'merged'
  const level = (route.params.level || null) as JournalLevel | null
  const q = route.params.q ?? ''
  const range = logRange(route.params.range)

  const slotName = source.startsWith('slot:') ? source.slice('slot:'.length) : null
  const slots = useSlots()
  const historical = useLogsHistorical({ source, level, q: q || null })
  const stream = useLogsStream({ follow, source, level, q: q || null })
  const slotStream = useSlotLogsStream(slotName, { follow })

  const lines = useMemo(() => {
    const buffer = createLogBuffer(LOG_MAX)
    buffer.push((historical.data?.entries ?? []).map(toLine))
    buffer.push(stream.ring.map(toLine))
    buffer.push(
      slotStream.ring.map((r) => ({
        ts: r.ts,
        level: r.level,
        source: r.source,
        text: r.msg,
      })),
    )
    return buffer.view({ level: level || undefined, q: q || undefined }).filter((l) => lineInRange(l.ts, range, new Date()))
  }, [historical.data, stream.ring, slotStream.ring, level, q, range])

  useEffect(() => {
    const el = logRef.current
    if (!el || !follow) return
    el.scrollTop = el.scrollHeight
  }, [lines, follow])

  const onScroll = () => {
    const el = logRef.current
    if (!el) return
    if (el.scrollHeight - el.scrollTop - el.clientHeight > 8) setFollow(false)
  }

  const download = () => {
    const a = document.createElement('a')
    a.href = `data:text/plain;charset=utf-8,${encodeURIComponent(buildLogExport(lines))}`
    a.download = 'hal0-log.txt'
    document.body.appendChild(a)
    a.click()
    a.remove()
  }

  const sourceOptions = [
    { value: 'merged', label: COPY.label.hal0 },
    { value: 'system', label: COPY.label.system },
    { value: 'memory', label: COPY.label.memory },
    ...(slots.data ?? []).map((s) => ({ value: `slot:${s.name}`, label: s.name })),
  ]

  return (
    <div className="ac-pg">
      <Card title="" tip={undefined}>
        <div className="ac-logbar">
          <Select label={COPY.tip.logsSource} value={source} options={sourceOptions} onChange={(v) => go(withParam(route, 'source', v))} />
          <Select
            label={COPY.tip.logsLevel}
            value={level ?? ''}
            options={[
              { value: '', label: COPY.label.allLevels },
              { value: 'info', label: COPY.label.info },
              { value: 'warn', label: COPY.label.warn },
              { value: 'error', label: COPY.label.error },
            ]}
            onChange={(v) => go(withParam(route, 'level', v || null))}
          />
          <TextInput label={COPY.tip.logsSearch} value={q} placeholder={COPY.label.search} onChange={(v) => go(withParam(route, 'q', v || null))} />
          <Select
            label={COPY.tip.logsRange}
            value={range}
            options={LOG_RANGES.map((r) => ({ value: r, label: COPY.label[`logRange${r}`] }))}
            onChange={(v) => go(withParam(route, 'range', v))}
          />
          <div className="ac-spacer" />
          <Button variant={follow ? 'primary' : 'ghost'} size="sm" icon={follow ? 'pause' : 'play'} onClick={() => setFollow((f) => !f)}>
            {follow ? COPY.action.pause : COPY.action.follow}
          </Button>
          <Button variant={wrap ? 'primary' : 'ghost'} size="sm" onClick={() => setWrap((w) => !w)}>
            {COPY.action.wrap}
          </Button>
          <Button variant="ghost" size="sm" icon="down" onClick={download}>
            {COPY.action.download}
          </Button>
        </div>
        {lines.length === 0 ? (
          <EmptyState title={String(COPY.text.noLogs)} />
        ) : (
          <div
            ref={logRef}
            className={`ac-log${wrap ? ' ac-log-wrap' : ''}`}
            onScroll={onScroll}
            data-follow={follow ? 'on' : 'off'}
          >
            {lines.map((l, i) => (
              <div key={`${l.ts}-${i}`} className="ac-log-line" data-level={l.level}>
                <span className="ac-log-ts">{shortTime(l.ts)}</span>
                <span className="ac-log-lv">{String(l.level).toUpperCase()}</span>
                <span className="ac-log-text">{l.text}</span>
              </div>
            ))}
          </div>
        )}
        <div className="ac-logfoot">
          <span className="ac-note">{`${COPY.label.showing} ${lines.length} ${COPY.label.lines}`}</span>
          <span className="ac-logfoot-r">
            <span className="ac-note">{String(COPY.text.toSupport)}</span>
            <span className="ac-follow">
              <StateMark tone={follow ? 'ok' : 'idle'} tip={follow ? COPY.label.followingLive : COPY.label.paused} />
              {follow ? COPY.label.followingLive : COPY.label.paused}
            </span>
            {onDiagnostics ? (
              <button type="button" className="ac-link" onClick={onDiagnostics}>
                {COPY.label.sendToSupport}
              </button>
            ) : null}
          </span>
        </div>
      </Card>
    </div>
  )
}
