import { useState } from 'react'
import { CopyButton, Modal } from '../../ui'
import { COPY } from './copy'
import { PluginCard } from './PluginCard'
import { useAreaAgents, usePluginHealth } from './rows'

export interface DiagnosticsProps {
  open: boolean
  onClose(): void
}

export const BUNDLE_COMMAND = 'hal0 doctor bundle'

/**
 * The support bundle. The generator is CLI only (`hal0 doctor bundle`,
 * src/hal0/cli/doctor_bundle.py) and no web route serves it, so the modal
 * gives the command to copy and what a bundle holds, not a build button.
 */
export function Diagnostics({ open, onClose }: DiagnosticsProps) {
  const agentQuery = useAreaAgents()
  const plugin = usePluginHealth(agentQuery.status === 'ok' ? agentQuery.data : [])
  const pluginMissing = agentQuery.status === 'unavailable' || plugin.missing
  return (
    <Modal title={COPY.label.diagnostic} open={open} onClose={onClose}>
      <p className="ac-note">{String(COPY.text.bundleWhat)}</p>
      <div className="ac-cmd">
        <code>{BUNDLE_COMMAND}</code>
        <CopyButton value={BUNDLE_COMMAND} label={COPY.action.copy} />
      </div>
      <p className="ac-note">{String(COPY.text.noBundle)}</p>
      <PluginCard health={plugin.health} missing={pluginMissing} />
    </Modal>
  )
}
