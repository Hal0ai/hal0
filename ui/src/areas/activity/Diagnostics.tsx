import { useState } from 'react'
import { DiagnosticsBundle } from '../../features/diagnostics/DiagnosticsBundle'
import { CopyButton, Modal } from '../../ui'
import { COPY } from './copy'
import { PluginCard } from './PluginCard'
import { useAreaAgents, usePluginHealth } from './rows'

export interface DiagnosticsProps {
  open: boolean
  onClose(): void
}

export const BUNDLE_COMMAND = 'hal0 doctor bundle'

/** The support bundle: download it here, or run the same command on the box when the page is down. */
export function Diagnostics({ open, onClose }: DiagnosticsProps) {
  const agentQuery = useAreaAgents()
  const plugin = usePluginHealth(agentQuery.status === 'ok' ? agentQuery.data : [])
  const pluginMissing = agentQuery.status === 'unavailable' || plugin.missing
  return (
    <Modal title={COPY.label.diagnostic} open={open} onClose={onClose}>
      <DiagnosticsBundle />
      <p className="ac-note">{String(COPY.text.bundleCommand)}</p>
      <div className="ac-cmd">
        <code>{BUNDLE_COMMAND}</code>
        <CopyButton value={BUNDLE_COMMAND} label={COPY.action.copy} />
      </div>
      <PluginCard health={plugin.health} missing={pluginMissing} />
    </Modal>
  )
}
