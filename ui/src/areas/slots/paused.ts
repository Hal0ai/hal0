import { useAreaQuery } from '../../api/v2'
import type { ComfyStatus } from '../image/api'

/** The slots paused for a render, from the arbiter (`GET /api/comfyui/status`); none when it cannot be read. */
export function usePausedSlots(): string[] {
  const q = useAreaQuery<ComfyStatus>(['shell', 'comfyui-status'], '/api/comfyui/status', { refetchMs: 5000 })
  return q.status === 'ok' ? (q.data.arbiter?.unload_set ?? []) : []
}
