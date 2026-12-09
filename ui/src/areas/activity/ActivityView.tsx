import './activity.css'
import { useState } from 'react'
import { useRoute, type Route } from '../../app/route'
import { useSlots } from '../../api/hooks/useSlots'
import { useAreaQuery, type SlotLike } from '../../api/v2'
import { useBoxMemory } from '../../api/v2/boxMemory'
import { Button, PageHeader, Tabs } from '../../ui'
import { COPY } from './copy'
import { Diagnostics } from './Diagnostics'
import { EventsTab } from './EventsTab'
import { LogsTab } from './LogsTab'
import { NowTab } from './NowTab'
import { RunsTab } from './RunsTab'
import { UsageTab } from './UsageTab'
import { usePausedSlots } from '../slots/paused'
import { countSlots } from '../slots/rows'
import { useVerdictInput } from './rows'
import { VerdictStrip } from './VerdictStrip'
import { verdict } from './verdict'

export const ACTIVITY_TABS = ['now', 'runs', 'usage', 'events', 'logs'] as const
export type ActivityTab = (typeof ACTIVITY_TABS)[number]

/** The tab of a route; anything unknown is the first tab. */
export function tabOf(value: string | undefined): ActivityTab {
  return (ACTIVITY_TABS as readonly string[]).includes(value ?? '') ? (value as ActivityTab) : 'now'
}

const TAB_LIST = [
  { value: 'now' as const, label: COPY.tab.now },
  { value: 'runs' as const, label: COPY.tab.runs },
  { value: 'usage' as const, label: COPY.tab.usage },
  { value: 'events' as const, label: COPY.tab.events },
  { value: 'logs' as const, label: COPY.tab.logs },
]

export function ActivityView({ route }: { route: Route }) {
  const [, go] = useRoute()
  const [diagnostics, setDiagnostics] = useState(false)
  const tab = tabOf(route.tab)
  const problems = verdict(useVerdictInput())
  const slots = useSlots().data ?? []
  const free = useBoxMemory()?.freeGb
  // The same list and the same rule as the shell's count (Rail): /api/slots alone, never the
  // status union, which can hold a slot the real list does not (#4571).
  const paused = usePausedSlots()
  const counted = useAreaQuery<SlotLike[]>(['shell', 'slots'], '/api/slots')
  const counts = counted.status === 'ok' ? countSlots(counted.data, paused) : { loaded: 0, total: 0 }
  const summary = {
    loaded: counts.loaded,
    total: counts.total,
    serving: slots.filter((x) => String(x.state ?? '').toLowerCase() === 'serving').length,
    free: typeof free === 'number' ? free : null,
  }

  return (
    <div className="ac-area">
      <PageHeader
        title={COPY.label.area}
        tip={String(COPY.text.pageTip)}
        tabs={
          <Tabs
            label={COPY.label.sections}
            value={tab}
            tabs={TAB_LIST.map((t) => (t.value === 'now' && problems.length > 0 ? { ...t, count: problems.length, attention: true } : t))}
            onChange={(v) => go({ area: 'activity', tab: v, params: {} })}
          />
        }
        actions={
          <Button variant="ghost" size="sm" icon="box" onClick={() => setDiagnostics(true)}>
            {COPY.action.diagnostics}
          </Button>
        }
      />
      {tab === 'now' ? <VerdictStrip problems={problems} summary={summary} /> : null}
      {tab === 'now' ? <NowTab route={route} /> : null}
      {tab === 'usage' ? <UsageTab route={route} /> : null}
      {tab === 'events' ? <EventsTab route={route} /> : null}
      {tab === 'logs' ? <LogsTab route={route} onDiagnostics={() => setDiagnostics(true)} /> : null}
      {tab === 'runs' ? <RunsTab route={route} /> : null}
      <Diagnostics open={diagnostics} onClose={() => setDiagnostics(false)} />
    </div>
  )
}
