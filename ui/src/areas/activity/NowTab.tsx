import { useEffect, useRef, useState } from 'react'
import { useHardware } from '../../api/hooks/useHardware'
import { useSlots } from '../../api/hooks/useSlots'
import { useStatsHardware } from '../../api/hooks/useStatsHardware'
import { useStatsPower } from '../../api/hooks/useStatsPower'
import { useSystemStats } from '../../api/hooks/useSystemStats'
import { useSlotActivity } from '../../api/hooks/useSlotActivity'
import { useBoxMemory } from '../../api/v2/boxMemory'
import type { Route } from '../../app/route'
import { toHash } from '../../app/route'
import { AgentMark, Button, Card, Drawer, Meter, EmptyState, Icon, KeyValue, laneOf, ListGrid, Spark, StateMark, type Column } from '../../ui'
import { toSlot } from '../../app/links'
import { COPY } from './copy'
import { PluginStrip } from './PluginStrip'
import { callersBySlot, hardwareRows, servingRows, servingTip, servingTone, useAreaAgents } from './rows'

export interface NowTabProps {
  route: Route
}

const TRAIL = 48
const TRAIL_MS = 5000

/** The last readings of each metric, kept here because the API serves only the speed history. A point lands every few seconds. */
function useTrails(latest: Record<string, number | null>): Record<string, number[]> {
  const now = useRef(latest)
  now.current = latest
  const [trails, setTrails] = useState<Record<string, number[]>>({})
  useEffect(() => {
    const push = () =>
      setTrails((prev) => {
        const next: Record<string, number[]> = {}
        for (const [k, v] of Object.entries(now.current)) {
          if (v === null) continue
          const old = prev[k] ?? [v]
          next[k] = [...old, v].slice(-TRAIL)
        }
        return next
      })
    push()
    const id = setInterval(push, TRAIL_MS)
    return () => clearInterval(id)
  }, [])
  // A metric that first reads now gets its first point now, not at the next tick.
  const seen = Object.entries(latest).filter(([, v]) => v !== null).map(([k]) => k).join(',')
  useEffect(() => {
    setTrails((prev) => {
      const next = { ...prev }
      for (const [k, v] of Object.entries(now.current)) if (v !== null && !(k in next)) next[k] = [v, v]
      return next
    })
  }, [seen])
  return trails
}

/** "35 %" becomes a number and a small dim unit. */
function reading(value: string) {
  const at = value.indexOf(' ')
  if (at < 0) return value
  return (
    <span className="ac-reading">
      {value.slice(0, at)} <i className="ac-unit">{value.slice(at + 1)}</i>
    </span>
  )
}

export function NowTab({ route }: NowTabProps) {
  const [openRow, setOpenRow] = useState<{ kind: 'hw' | 'serve'; key: string } | null>(null)
  const slotQuery = useSlots()
  const systemStats = useSystemStats()
  const agentQuery = useAreaAgents()
  const hardware = useHardware()
  const power = useStatsPower()
  const activity = useSlotActivity('15m')
  const statsHardware = useStatsHardware()
  const box = useBoxMemory()

  const agents = agentQuery.status === 'ok' ? agentQuery.data : []

  const hwRows = hardwareRows({
    stats: statsHardware.data,
    power: power.data,
    hardware: hardware.data,
    fleet: activity.data?.fleet,
  })
  const trails = useTrails(Object.fromEntries(hwRows.map((r) => [r.key, r.raw])))
  const serving = servingRows({
    slots: slotQuery.data ?? [],
    stats: systemStats.data,
    callers: callersBySlot(agents),
  })
  const focus = route.params.slot
  const shown = focus ? serving.filter((r) => r.slot === focus) : serving

  const hwColumns: Column<(typeof hwRows)[number]>[] = [
    {
      key: 'metric',
      header: '',
      kind: 'text',
      cell: (r) => (
        <span className="ac-hwname">
          <StateMark tone={r.tone} tip={r.tone === 'warn' ? String(COPY.tip.hwHot) : String(COPY.tip.hwOk)} />
          {r.metric}
          <span className="ac-info" data-tip={r.tip} tabIndex={0}>
            <Icon name="info" />
          </span>
        </span>
      ),
      tip: (r) => r.metric,
      phone: 'line',
    },
    {
      key: 'value',
      header: '',
      kind: 'num',
      cell: (r) => (
        <span className="ac-hwval">
          {reading(r.value)}
          {r.sub ? <i className="ac-hwsub">{r.sub}</i> : null}
        </span>
      ),
      tip: (r) => r.value,
      phone: 'line',
    },
    {
      key: 'spark',
      header: '',
      kind: 'chips',
      cell: (r) => {
        const pts = r.points.length > 1 ? r.points : (trails[r.key] ?? [])
        return pts.length > 1 ? <Spark points={pts} label={r.tip} /> : null
      },
      phone: 'line',
    },
  ]

  const servingColumns: Column<(typeof serving)[number]>[] = [
    {
      key: 'slot',
      header: COPY.header.slot,
      kind: 'pill',
      cell: (r) => (
        <span className="ac-slotcell">
          <span className="ac-slotname" data-lane={laneOf(r.slot)}>
            <StateMark tone={servingTone(r.state)} tip={servingTip(r.state)} />
            {r.slot}
          </span>
          <span className="ac-model">{r.model ?? ''}</span>
        </span>
      ),
      tip: (r) => `${r.slot} ${r.model ?? ''}`,
      phone: 'line',
    },
    {
      key: 'agents',
      header: COPY.header.forAgent,
      kind: 'chips',
      cell: (r) =>
        r.agents.length > 0 ? (
          <span className="ac-foragent">
            <AgentMark name={r.agents[0]} />
            {r.agents.length > 1 ? `${r.agents[0]} +${r.agents.length - 1}` : r.agents[0]}
          </span>
        ) : null,
      tip: (r) => r.agents.join(', '),
      phone: 'drop',
    },
    {
      key: 'speed',
      header: COPY.header.speed,
      kind: 'num',
      cell: (r) => (r.speed === null || r.speed <= 0 ? '' : <>{r.speed.toFixed(1)} <i className="ac-unit">{COPY.label.tokS}</i></>),
      tip: (r) => (r.speed === null ? '' : `${r.speed.toFixed(1)} tok/s`),
      phone: 1,
    },
    { key: 'inflight', header: COPY.header.inflight, kind: 'num', cell: (r) => (r.queue === null ? '' : String(r.queue)), tip: (r) => (r.queue === null ? '' : `${r.queue}`), phone: 'drop' },
  ]

  const drawerHw = openRow?.kind === 'hw' ? (hwRows.find((r) => r.key === openRow.key) ?? null) : null
  const drawerServe = openRow?.kind === 'serve' ? (serving.find((r) => r.slot === openRow.key) ?? null) : null
  const limit = box?.totalGb ?? 0
  const free = box?.freeGb ?? 0
  const slotParts = Object.entries(box?.slotGb ?? {}).map(([name, gb]) => ({ name, gb }))
  const slotsGb = slotParts.reduce((a, p) => a + p.gb, 0)
  // The part of the shared pool that no slot of this box holds: the system and other guests.
  const system = Math.max(0, limit - free - slotsGb)
  const tones = ['live', 'ok', 'warn', 'err'] as const
  const memParts = [
    { key: 'sys', value: system, tone: 'idle' as const, tip: `${COPY.label.sysUsed} ${system.toFixed(1)} GB`, lane: 'other', label: COPY.label.sys },
    ...slotParts.map((p, i) => ({ key: p.name, value: p.gb, tone: tones[i % tones.length] as (typeof tones)[number], tip: `${p.name} ${p.gb.toFixed(1)} GB`, lane: laneOf(p.name), label: p.gb > limit / 16 ? `${p.name} ${p.gb.toFixed(1)}` : '' })),
    { key: 'free', value: free, tone: 'idle' as const, tip: `${COPY.label.freeLeg} ${free.toFixed(1)} GB`, lane: 'free', label: `${COPY.label.free} ${free.toFixed(1)}` },
  ]

  return (
    <div className="ac-pg">
      {limit > 0 ? (
        <Card title={COPY.label.memory} tip={COPY.tip.memory} actions={<span className="ac-memfree">{COPY.label.free} <b>{free.toFixed(1)} GB</b></span>}>
          <div className="ac-mem">
            <p className="ac-note">{`${limit.toFixed(0)} GB ${box?.pool === 'gpu' ? COPY.text.sharedBy : COPY.text.heldBy}`}</p>
            <Meter parts={memParts} total={limit} />
            <ul className="ac-mem-legend">
              {memParts.map((p) => (
                <li key={p.key} data-lane={p.lane}>
                  <i className="ac-sw" />
                  {p.tip}
                </li>
              ))}
            </ul>
            <a className="ac-link" href={toHash({ area: 'slots', params: {} })}>
              {String(COPY.text.loadUnload)}
            </a>
          </div>
        </Card>
      ) : null}
      <div className="ac-cols">
        <Card title={COPY.label.hardware} tip={COPY.tip.hardware} actions={<span className="ac-note">{COPY.label.lastFew}</span>}>
          <ListGrid
            id="hardware"
            columns={hwColumns}
            groups={[{ key: 'hardware', rows: hwRows }]}
            rowKey={(r) => r.key}
            onRowClick={(r) => setOpenRow({ kind: 'hw', key: r.key })}
            empty={<EmptyState title={String(COPY.text.nothingRunning)} />}
          />
        </Card>
        <Card title={COPY.label.serving} tip={COPY.tip.serving}>
          <ListGrid
            id="serving"
            columns={servingColumns}
            groups={[{ key: 'serving', rows: shown }]}
            rowKey={(r) => r.slot}
            onRowClick={(r) => setOpenRow({ kind: 'serve', key: r.slot })}
            empty={<EmptyState title={String(COPY.text.nothingRunning)} />}
          />
          <p className="ac-note ac-card-foot">{String(COPY.text.queueNote)}</p>
        </Card>
      </div>
      <PluginStrip />
      <Drawer title={drawerHw ? drawerHw.metric : (drawerServe?.slot ?? '')} open={drawerHw !== null || drawerServe !== null} onClose={() => setOpenRow(null)}>
        {drawerHw ? (
          <KeyValue
            rows={[
              { label: COPY.label.reading, value: drawerHw.value },
              { label: COPY.label.whatItIs, value: drawerHw.tip },
              ...(drawerHw.sub ? [{ label: COPY.label.disk, value: drawerHw.sub }] : []),
            ]}
          />
        ) : null}
        {drawerServe ? (
          <>
            <KeyValue
              rows={[
                { label: COPY.header.slot, value: drawerServe.slot },
                { label: COPY.header.forAgent, value: drawerServe.agents.join(', ') },
                { label: COPY.header.speed, value: drawerServe.speed === null ? '' : `${drawerServe.speed.toFixed(1)} ${COPY.label.tokS}` },
                { label: COPY.header.inflight, value: drawerServe.queue === null ? '' : String(drawerServe.queue) },
              ]}
            />
            <a href={toHash(toSlot(drawerServe.slot))}>
              <Button variant="ghost" size="sm">{COPY.action.slot}</Button>
            </a>
          </>
        ) : null}
      </Drawer>
    </div>
  )
}
