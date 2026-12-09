import { useState } from 'react'
import type { PluginHealth } from '../../api/v2/types'
import { AgentMark, Card, Drawer, KeyValue, ListGrid, StateMark, Unavailable, type Column } from '../../ui'
import { COPY, pieceTip } from './copy'

/** The five pieces of the plugin bundle, in the order the prototype shows them. */
export const PLUGIN_PIECES = ['provider', 'memory', 'map', 'runs', 'events'] as const

const PIECE_LABEL: Record<string, string> = {
  provider: COPY.label.provider,
  memory: COPY.label.memory,
  map: COPY.label.map,
  runs: COPY.label.runs,
  events: COPY.label.events,
}

export interface PluginCardProps {
  health: PluginHealth[]
  /** True when the health route did not answer. */
  missing?: boolean
}

const pieceTone = (state: string | undefined) => (state === 'degraded' ? 'warn' : state === 'ok' ? 'ok' : 'idle')

export function PluginCard({ health, missing }: PluginCardProps) {
  const [open, setOpen] = useState<string | null>(null)
  if (missing) return <Unavailable reason={String(COPY.text.pluginUnavailable)} />

  const columns: Column<PluginHealth>[] = [
    {
      key: 'agent',
      header: COPY.header.agent,
      kind: 'text',
      cell: (r) => <AgentMark name={r.agent} />,
      phone: 'line',
    },
    {
      key: 'pieces',
      header: COPY.header.pieces,
      kind: 'chips',
      cell: (r) => (
        <span className="ac-pieces">
          {PLUGIN_PIECES.map((p) => (
            <StateMark key={p} tone={pieceTone(r.pieces[p])} tip={pieceTip(p, r.pieces[p] === 'degraded')} />
          ))}
        </span>
      ),
      phone: 'line',
    },
  ]

  const current = health.find((h) => h.agent === open) ?? null

  return (
    <Card title={COPY.label.plugin} tip={COPY.tip.pluginHealth}>
      <ListGrid
        id="plugin"
        columns={columns}
        groups={[{ key: 'plugin', rows: health }]}
        rowKey={(r) => r.agent}
        onRowClick={(r) => setOpen(r.agent)}
        empty={<span>{String(COPY.text.noPieces)}</span>}
      />
      <Drawer title={COPY.label.plugin} open={current !== null} onClose={() => setOpen(null)}>
        {current ? (
          <KeyValue
            rows={PLUGIN_PIECES.map((p) => ({
              label: PIECE_LABEL[p],
              value: <StateMark tone={pieceTone(current.pieces[p])} tip={pieceTip(p, current.pieces[p] === 'degraded')} />,
              tip: pieceTip(p, current.pieces[p] === 'degraded'),
            }))}
          />
        ) : null}
      </Drawer>
    </Card>
  )
}
