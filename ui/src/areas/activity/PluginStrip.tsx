import { useState } from 'react'
import { Button, Drawer, StateMark } from '../../ui'
import { COPY } from './copy'
import { PluginCard, PLUGIN_PIECES } from './PluginCard'
import { useAreaAgents, usePluginHealth } from './rows'

/** The plugin bundle on Now: one line, and the per-agent card behind Details. */
export function PluginStrip() {
  const [open, setOpen] = useState(false)
  const agentQuery = useAreaAgents()
  const plugin = usePluginHealth(agentQuery.status === 'ok' ? agentQuery.data : [])
  const degraded = plugin.health.flatMap((h) => PLUGIN_PIECES.filter((p) => h.pieces[p] === 'degraded'))
  const reported = plugin.health.length > 0
  const silent = plugin.silent.length > 0
  const tone = degraded.length > 0 ? 'warn' : reported && !silent ? 'ok' : 'idle'
  const line =
    degraded.length > 0
      ? String(COPY.text.pluginSomeBad)
      : !reported
        ? String(COPY.text.pluginNone)
        : silent
          ? `${COPY.text.pluginSilent} ${plugin.silent.join(', ')}.`
          : String(COPY.text.pluginAllOk)
  return (
    <section className="ac-plugin">
      <StateMark tone={tone} tip={line} />
      <b>{COPY.label.hermesPlugin}</b>
      <span className="ac-plugin-line">{line}</span>
      <Button variant="ghost" size="sm" onClick={() => setOpen(true)}>
        {COPY.action.details}
      </Button>
      <Drawer title={COPY.label.hermesPlugin} open={open} onClose={() => setOpen(false)}>
        <PluginCard health={plugin.health} missing={plugin.missing && !reported} />
      </Drawer>
    </section>
  )
}
