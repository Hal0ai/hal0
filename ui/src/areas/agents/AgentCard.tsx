import { usePluginHealth } from '../../api/v2/agents'
import type { PluginHealth } from '../../api/v2/types'
import { StateMark } from '../../ui'
import { COPY, fill } from './copy'

/** The first plugin piece that is not ok, or null when every piece is ok. */
export function degradedPiece(health: PluginHealth | null): string | null {
  if (!health) return null
  const bad = Object.entries(health.pieces ?? {}).find(([, v]) => v !== 'ok')
  return bad ? bad[0] : null
}

/** The mark on an agent's row when a piece of its plugin is degraded. Nothing when all is well. */
export function HealthMark({ health }: { health: PluginHealth | null }) {
  const piece = degradedPiece(health)
  return piece ? <StateMark tone="warn" tip={fill(String(COPY.tip.degraded), { piece })} /> : null
}

/** The mark with its own health read. */
export function HealthMarkHost({ name }: { name: string }) {
  const health = usePluginHealth(name)
  return <HealthMark health={health.status === 'ok' ? health.data : null} />
}
