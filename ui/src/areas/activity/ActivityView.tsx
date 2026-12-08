import './activity.css'
import { useState } from 'react'
import { useRoute, type Route } from '../../app/route'
import { IconButton, Tabs } from '../../ui'
import { COPY } from './copy'
import { Diagnostics } from './Diagnostics'
import { EventsTab } from './EventsTab'
import { LogsTab } from './LogsTab'
import { NowTab } from './NowTab'
import { RunsTab } from './RunsTab'
import { UsageTab } from './UsageTab'
import { useVerdictInput } from './rows'
import { VerdictStrip } from './VerdictStrip'
import { verdict } from './verdict'

export const ACTIVITY_TABS = ['now', 'usage', 'events', 'logs', 'runs'] as const
export type ActivityTab = (typeof ACTIVITY_TABS)[number]

/** The tab of a route; anything unknown is the first tab. */
export function tabOf(value: string | undefined): ActivityTab {
  return (ACTIVITY_TABS as readonly string[]).includes(value ?? '') ? (value as ActivityTab) : 'now'
}

const TAB_LIST = [
  { value: 'now' as const, label: COPY.tab.now },
  { value: 'usage' as const, label: COPY.tab.usage },
  { value: 'events' as const, label: COPY.tab.events },
  { value: 'logs' as const, label: COPY.tab.logs },
  { value: 'runs' as const, label: COPY.tab.runs },
]

export function ActivityView({ route }: { route: Route }) {
  const [, go] = useRoute()
  const [diagnostics, setDiagnostics] = useState(false)
  const tab = tabOf(route.tab)
  const problems = verdict(useVerdictInput())

  return (
    <div className="ac-area">
      <VerdictStrip problems={problems} />
      <div className="ac-bar">
        <Tabs
          label={COPY.label.sections}
          value={tab}
          tabs={TAB_LIST}
          onChange={(v) => go({ area: 'activity', tab: v, params: {} })}
        />
        <IconButton icon="tool" label={COPY.action.diagnostics} onClick={() => setDiagnostics(true)} />
      </div>
      {tab === 'now' ? <NowTab route={route} /> : null}
      {tab === 'usage' ? <UsageTab route={route} /> : null}
      {tab === 'events' ? <EventsTab route={route} /> : null}
      {tab === 'logs' ? <LogsTab route={route} /> : null}
      {tab === 'runs' ? <RunsTab route={route} /> : null}
      <Diagnostics open={diagnostics} onClose={() => setDiagnostics(false)} />
    </div>
  )
}
