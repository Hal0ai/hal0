import { useHardware } from '../../api/hooks/useHardware'
import { useSlots } from '../../api/hooks/useSlots'
import { useStatsHardware } from '../../api/hooks/useStatsHardware'
import { useStatsPower } from '../../api/hooks/useStatsPower'
import { useSystemStats } from '../../api/hooks/useSystemStats'
import { useThroughputHistory } from '../../api/hooks/useThroughputHistory'
import type { Route } from '../../app/route'
import { AgentMarks, Card, EmptyState, ListGrid, SlotPill, Spark, StateMark, type Column } from '../../ui'
import { COPY } from './copy'
import { PluginCard } from './PluginCard'
import { callersBySlot, hardwareRows, servingRows, servingTip, servingTone, useAreaAgents, usePluginHealth } from './rows'

export interface NowTabProps {
  route: Route
}

export function NowTab({ route }: NowTabProps) {
  const slotQuery = useSlots()
  const systemStats = useSystemStats()
  const agentQuery = useAreaAgents()
  const hardware = useHardware()
  const power = useStatsPower()
  const throughput = useThroughputHistory()
  const statsHardware = useStatsHardware()

  const agents = agentQuery.status === 'ok' ? agentQuery.data : []
  const plugin = usePluginHealth(agents)
  const pluginMissing = agentQuery.status === 'unavailable' || plugin.missing

  const hwRows = hardwareRows({
    stats: statsHardware.data,
    power: power.data,
    throughput: throughput.data,
    hardware: hardware.data,
  })
  const serving = servingRows({
    slots: slotQuery.data ?? [],
    stats: systemStats.data,
    callers: callersBySlot(agents),
  })
  const focus = route.params.slot
  const shown = focus ? serving.filter((r) => r.slot === focus) : serving

  const hwColumns: Column<(typeof hwRows)[number]>[] = [
    { key: 'metric', header: COPY.header.metric, kind: 'text', cell: (r) => r.metric, phone: 'line' },
    {
      key: 'spark',
      header: '',
      kind: 'chips',
      cell: (r) => (r.points.length > 0 ? <Spark points={r.points} label={COPY.tip.speed} /> : null),
      phone: 'drop',
    },
    { key: 'value', header: COPY.header.value, kind: 'num', cell: (r) => r.value, tip: (r) => r.value, phone: 1 },
  ]

  const servingColumns: Column<(typeof serving)[number]>[] = [
    {
      key: 'state',
      header: '',
      kind: 'mark',
      cell: (r) => <StateMark tone={servingTone(r.state)} tip={servingTip(r.state)} />,
      phone: 'line',
    },
    { key: 'slot', header: COPY.header.slot, kind: 'pill', cell: (r) => <SlotPill slot={r.slot} kind={r.kind} />, phone: 'line' },
    {
      key: 'agents',
      header: COPY.header.agents,
      kind: 'chips',
      cell: (r) => (r.agents.length > 0 ? <AgentMarks names={r.agents} /> : null),
      tip: (r) => r.agents.join(', '),
      phone: 'drop',
    },
    { key: 'speed', header: COPY.header.speed, kind: 'num', cell: (r) => (r.speed === null ? '' : r.speed.toFixed(1)), tip: (r) => (r.speed === null ? '' : `${r.speed.toFixed(1)} tok/s`), phone: 1 },
    { key: 'first', header: COPY.header.first, kind: 'num', cell: (r) => (r.first === null ? '' : String(r.first)), tip: (r) => (r.first === null ? '' : `${r.first} ms`), phone: 'drop' },
    { key: 'ctx', header: COPY.header.ctx, kind: 'num', cell: (r) => (r.ctx === null ? '' : String(r.ctx)), tip: (r) => (r.ctx === null ? '' : `${r.ctx}`), phone: 'drop' },
    { key: 'queue', header: COPY.header.queue, kind: 'num', cell: (r) => (r.queue === null ? '' : String(r.queue)), tip: (r) => (r.queue === null ? '' : `${r.queue}`), phone: 'drop' },
  ]

  return (
    <div className="ac-cols">
      <Card title={COPY.label.hardware} tip={COPY.tip.hardware}>
        <ListGrid
          id="hardware"
          columns={hwColumns}
          groups={[{ key: 'hardware', rows: hwRows }]}
          rowKey={(r) => r.key}
          empty={<EmptyState title={String(COPY.text.nothingRunning)} />}
        />
      </Card>
      <Card title={COPY.label.serving} tip={COPY.tip.serving}>
        <ListGrid
          id="serving"
          columns={servingColumns}
          groups={[{ key: 'serving', rows: shown }]}
          rowKey={(r) => r.slot}
          empty={<EmptyState title={String(COPY.text.nothingRunning)} />}
        />
      </Card>
      <PluginCard health={plugin.health} missing={pluginMissing} />
    </div>
  )
}
