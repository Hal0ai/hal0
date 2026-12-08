import { useState } from 'react'
import { Modal, Unavailable } from '../../ui'
import { COPY } from './copy'
import { PluginCard } from './PluginCard'
import { useAreaAgents, usePluginHealth } from './rows'

export interface DiagnosticsProps {
  open: boolean
  onClose(): void
}

/**
 * The support bundle. The generator is CLI only (`hal0 doctor bundle`,
 * src/hal0/cli/doctor_bundle.py) and no web route serves it, so the modal
 * says so instead of inventing a route. The retry checks again.
 */
export function Diagnostics({ open, onClose }: DiagnosticsProps) {
  const [tries, setTries] = useState(0)
  const agentQuery = useAreaAgents()
  const plugin = usePluginHealth(agentQuery.status === 'ok' ? agentQuery.data : [])
  const pluginMissing = agentQuery.status === 'unavailable' || plugin.missing
  return (
    <Modal title={COPY.label.diagnostic} open={open} onClose={onClose}>
      <Unavailable reason={String(COPY.text.noBundle)} retry={() => setTries((n) => n + 1)} />
      <PluginCard health={plugin.health} missing={pluginMissing} />
      <p className="ac-note">{tries > 0 ? String(COPY.text.checkedAgain) : COPY.tip.noBundle}</p>
    </Modal>
  )
}
