import { useMemo } from 'react'
import { useAreaQuery } from '../../api/v2'
import { modelRows, ROUTES, slotModelLabel } from './rows'

/** Names the model a slot holds the way the Slots page does: the registry name, never the engine's alias. */
export function useSlotModelLabel(): (slot: unknown) => string {
  const modelsQ = useAreaQuery<{ models?: unknown[] }>(['models'], ROUTES.models)
  const registry = useMemo(() => (modelsQ.status === 'ok' ? modelRows(modelsQ.data.models ?? []) : []), [modelsQ])
  return (slot) => slotModelLabel(slot, registry)
}
