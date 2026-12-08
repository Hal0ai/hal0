// GET /api/stats/usage?window=1h|24h|7d|30d|90d: who used the box over a window
// (src/hal0/metrics/read.py::usage_rollup). Tokens, speed, latency and errors per slot
// and per model, and the tokens of each bucket per slot for the chart.

import { useQuery } from '@tanstack/react-query'
import { apiGet } from '../client'
import { ENDPOINTS } from '../endpoints'

export type UsageWindow = '1h' | '24h' | '7d' | '30d' | '90d'

export interface UsageRowRaw {
  key: string
  requests: number
  errors: number
  tokens_in: number
  tokens_out: number
  tps_avg: number | null
  ttft_p50_ms: number | null
}

export interface StatsUsage {
  window: UsageWindow
  from: string
  to: string
  bucket_s: number
  buckets: Array<{ ts: string; tokens: Record<string, number> }>
  totals: {
    requests: number
    errors: number
    tokens_in: number
    tokens_out: number
    tps_avg: number | null
    ttft_ms: { p50: number | null; p95: number | null }
    queue_ms: { p50: number | null; p95: number | null }
  }
  by_slot: UsageRowRaw[]
  by_model: UsageRowRaw[]
}

export function useStatsUsage(window: UsageWindow) {
  return useQuery<StatsUsage>({
    queryKey: ['stats', 'usage', window],
    queryFn: () => apiGet<StatsUsage>(`${ENDPOINTS.statsUsage}?window=${window}`),
    refetchInterval: 30_000,
    retry: false,
  })
}
