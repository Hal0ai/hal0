// Memory on this box, read one way everywhere (ADR-0039). The budget comes from
// `/api/stats/hardware` `.memory`; the GPU pool and the RAM are different resources
// and are never summed. The pool is the GPU's when the box has one, else its RAM.
import { useMemoryBudget, type MemoryBudgetJson } from '../hooks/useStatsHardware'

export interface BoxMemory {
  /** Which pool the figures describe. */
  pool: 'gpu' | 'ram'
  totalGb: number
  usedGb: number
  freeGb: number
  /** Held by other guests of a shared pool (the `sys` part of the bar); 0 off the GPU. */
  otherGb: number
  /** GB held by each of this box's slots, by slot name (GPU pool only). */
  slotGb: Record<string, number>
}

/** The memory of this box from one budget; null while it is unread or the box reports no total. */
export function boxMemory(budget: MemoryBudgetJson | undefined): BoxMemory | null {
  if (!budget) return null
  const gpu = budget.gpu
  if (gpu && gpu.total_gb > 0) {
    const slotGb: Record<string, number> = {}
    for (const s of gpu.this_box) slotGb[s.slot] = s.gb
    if (gpu.image_engine_slot && gpu.image_engine_gb > 0) slotGb[gpu.image_engine_slot] = gpu.image_engine_gb
    return { pool: 'gpu', totalGb: gpu.total_gb, usedGb: gpu.used_gb, freeGb: gpu.free_gb, otherGb: gpu.other_guests_gb, slotGb }
  }
  const ram = budget.ram
  if (ram && ram.limit_gb > 0) return { pool: 'ram', totalGb: ram.limit_gb, usedGb: ram.used_gb, freeGb: ram.free_gb, otherGb: 0, slotGb: {} }
  return null
}

/** What each pool is called, everywhere it shows. The GPU pool is the memory the GPU can address; RAM is the system's. */
export const POOL_LABEL: Record<BoxMemory['pool'], string> = { gpu: 'GPU memory', ram: 'System RAM' }
export const POOL_TIP: Record<BoxMemory['pool'], string> = {
  gpu: 'Memory the GPU can address. Slots on the NPU and CPU draw on it too.',
  ram: 'System RAM. This box has no GPU pool, so models load here.',
}

export function useBoxMemory(): BoxMemory | null {
  return boxMemory(useMemoryBudget().data)
}
