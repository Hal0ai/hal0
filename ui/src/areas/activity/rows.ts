import { useQueries } from '@tanstack/react-query'
import { apiGet } from '../../api/client'
import { useHardware, type Hardware } from '../../api/hooks/useHardware'
import { useServicesHealth } from '../../api/hooks/useServicesHealth'
import { gpuUtilReading } from '../../lib/gpuUtil'
import { useSlotActivity } from '../../api/hooks/useSlotActivity'
import { useSlots, type Slot } from '../../api/hooks/useSlots'
import { useStatsHardware, type StatsHardware } from '../../api/hooks/useStatsHardware'
import { useStatsPower, type StatsPower } from '../../api/hooks/useStatsPower'
import { useSystemStats, type SystemStats } from '../../api/hooks/useSystemStats'
import { useThroughputHistory, type ThroughputHistory } from '../../api/hooks/useThroughputHistory'
import { V2, useAreaQuery } from '../../api/v2'
import type { Agent, PluginHealth } from '../../api/v2/types'
import type { Tone } from '../../ui'
import { COPY } from './copy'
import { DISK_LOW_SHARE, HOT_C, type VerdictInput } from './verdict'

/** The states in which a slot holds a model and can answer (src/hal0/slots/state.py, DISPATCHABLE_STATES). */
export const LOADED_SLOT_STATES = new Set(['ready', 'serving', 'idle'])

/** The slot types that are features, not models (src/hal0/slots/_cfg_helpers.py). */
export const UTILITY_SLOT_TYPES = new Set(['embedding', 'reranking', 'tts', 'transcription', 'stt'])

export function slotKind(slot: Slot): 'model' | 'utility' {
  return UTILITY_SLOT_TYPES.has(String(slot.type ?? '').toLowerCase()) ? 'utility' : 'model'
}

/** The mark of a slot row. The state word lives in the tip, never in the row. */
export function servingTone(state: string): Tone {
  switch (String(state ?? '').toLowerCase()) {
    case 'serving':
      return 'live'
    case 'ready':
      return 'ok'
    case 'idle':
      return 'idle'
    case 'warming':
    case 'starting':
    case 'pulling':
      return 'warn'
    default:
      return 'err'
  }
}

export function servingTip(state: string): string {
  switch (String(state ?? '').toLowerCase()) {
    case 'serving':
      return COPY.state.serving
    case 'ready':
    case 'idle':
      return COPY.state.loaded
    case 'warming':
    case 'starting':
    case 'pulling':
      return COPY.state.warming
    case 'error':
      return COPY.state.error
    default:
      return COPY.state.unknown
  }
}

/** A reading from the box. An absent sensor is an empty value, never a zero and never NaN. */
export interface HardwareRow {
  key: string
  metric: string
  value: string
  /** A second line under the value (the disk's share that is free); empty when there is none. */
  sub: string
  /** The reading as a number, for the trail; null when the sensor is absent. */
  raw: number | null
  /** History from the box, oldest first; empty when only the live trail is known. */
  points: number[]
  /** ok, or warn when the reading is high enough to look at. */
  tone: 'ok' | 'warn'
  /** What the reading is, said once, for the info icon. */
  tip: string
}

export interface HardwareInput {
  stats: StatsHardware | undefined
  power: StatsPower | null
  hardware: Hardware | undefined
  /** The fleet duty series of /api/stats/activity, oldest first. */
  fleet?: { gpu_util: Array<number | null>; npu_util: Array<number | null> }
}

const num = (v: unknown): number | null => (typeof v === 'number' && Number.isFinite(v) ? v : null)

const pct = (v: number | null) => (v === null ? '' : `${Math.round(v)} %`)
const celsius = (v: number | null) => (v === null ? '' : `${Math.round(v)} C`)
const watts = (v: number | null) => (v === null ? '' : `${Math.round(v)} W`)
const gb = (v: number | null) => (v === null ? '' : `${v.toFixed(1)} GB`)


const series = (xs: Array<number | null> | undefined) => (xs ?? []).map((v) => (v === null ? 0 : v * 100))

export function hardwareRows(input: HardwareInput): HardwareRow[] {
  const stats = input.stats
  const power = input.power
  const diskTotal = num(input.hardware?.diskTotalMb)
  // Nothing read yet looks like 0 free of 0: that is no reading, not an empty disk.
  const diskMb = diskTotal === 0 && !input.hardware?.diskFreeMb ? null : num(input.hardware?.diskFreeMb)
  // The route returns utilisation as a 0..1 fraction (hardware.py gpu_util, cpu_util).
  const frac = (v: unknown) => {
    const n = num(v)
    return n === null ? null : n * 100
  }
  const gpu = frac(stats?.gpu_util)
  const pinned = gpuUtilReading(stats).pinned
  const cpu = frac(stats?.cpu_util)
  const temp = num(power?.gpu_temp_c) ?? num(power?.cpu_temp_c)
  const watt = num(power?.gpu_power_w)
  const disk = diskMb === null ? null : diskMb / 1024
  const share = diskMb !== null && diskTotal !== null && diskTotal > 0 ? diskMb / diskTotal : null
  const row = (
    key: string,
    metric: string,
    value: string,
    raw: number | null,
    tip: string,
    extra: Partial<HardwareRow> = {},
  ): HardwareRow => ({ key, metric, value, sub: '', raw, points: [], tone: 'ok', tip, ...extra })
  return [
    row('gpu', COPY.label.gpu, pct(gpu), gpu, String(pinned ? COPY.tip.hwGpuForced : COPY.tip.hwGpu), {
      sub: pinned ? COPY.label.forcedHigh : '',
      points: series(input.fleet?.gpu_util),
    }),
    // The kernel's power-state counter says awake, not busy: it reads 100% on a box whose device never suspends.
    row('npu', COPY.label.npu, '-', null, String(COPY.tip.hwNpuNoLoad)),
    row('cpu', COPY.label.cpu, pct(cpu), cpu, String(COPY.tip.hwCpu)),
    row('temp', COPY.label.temperature, celsius(temp), temp, String(COPY.tip.hwTemp), {
      tone: temp !== null && temp >= HOT_C ? 'warn' : 'ok',
    }),
    row('power', COPY.label.power, watts(watt), watt, String(COPY.tip.hwPower)),
    row('disk', COPY.label.disk, gb(disk), disk, String(COPY.tip.hwDisk), {
      sub: share === null ? '' : `${Math.round(share * 100)}% ${COPY.label.free}`,
      tone: share !== null && share <= DISK_LOW_SHARE ? 'warn' : 'ok',
    }),
  ]
}

/** One slot that is answering: serving a request, or holding one in flight. */
export interface ServingRow {
  slot: string
  kind: 'model' | 'utility'
  model: string | null
  state: string
  agents: string[]
  speed: number | null
  first: number | null
  ctx: number | null
  queue: number | null
}

export interface ServingInput {
  slots: Slot[]
  stats: SystemStats | undefined
  /** The agents that may call a slot, by slot name. */
  callers: Map<string, string[]>
}

export function servingRows(input: ServingInput): ServingRow[] {
  const inflight = new Map<string, number | null>()
  for (const s of input.stats?.slots ?? []) inflight.set(s.slot_id, num(s.inflight))
  return input.slots
    .filter((s) => String(s.state ?? '').toLowerCase() === 'serving' || (inflight.get(s.name) ?? 0) > 0)
    .map((s) => ({
      slot: s.name,
      kind: slotKind(s),
      model: s.model ?? null,
      state: String(s.state ?? ''),
      agents: input.callers.get(s.name) ?? [],
      speed: num(s.metrics?.tokens_per_sec) ?? num(s.metrics?.toks),
      first: num(s.metrics?.ttft),
      ctx: num(s.metrics?.ctx) ?? num(s.ctx_effective),
      queue: inflight.has(s.name) ? (inflight.get(s.name) ?? null) : null,
    }))
}

/** The plugin health of every agent, one query per agent. */
export function usePluginHealth(agents: Agent[]): { health: PluginHealth[]; missing: boolean; silent: string[] } {
  const queries = useQueries({
    queries: agents.map((a) => ({
      queryKey: ['activity', 'plugin-health', a.name],
      queryFn: () => apiGet<PluginHealth>(V2.pluginHealth(a.name)),
      retry: false,
    })),
  })
  const health: PluginHealth[] = []
  let missing = agents.length > 0
  // An agent whose route 404s (it has not reported yet) or fails is unknown, never ok.
  const silent: string[] = []
  queries.forEach((q, i) => {
    const agent = agents[i]
    if (!agent) return
    if (q.data) {
      missing = false
      health.push(q.data)
    } else if (!q.isPending) silent.push(agent.name)
  })
  return { health, missing, silent }
}

/** The 2.0 agent list, with the grants that say which slots an agent may call. */
export function useAreaAgents() {
  return useAreaQuery<Agent[]>(['activity', 'agents'], V2.agents)
}

/** Which agents may call which slot, by slot name. */
export function callersBySlot(agents: Agent[]): Map<string, string[]> {
  const map = new Map<string, string[]>()
  for (const agent of agents) {
    for (const slot of agent.grants?.slots ?? []) {
      const list = map.get(slot) ?? []
      list.push(agent.name)
      map.set(slot, list)
    }
  }
  return map
}

/** Everything the verdict needs, gathered from the kept hooks. */
export function useVerdictInput(): {
  slots: { name: string; state: string }[]
  health: PluginHealth[]
  engine: { state: string }
  disk: { freeBytes: number; totalBytes: number }
  tempC: number | null
  errors: NonNullable<VerdictInput['errors']>
} {
  const slots = useSlots()
  const power = useStatsPower()
  const hour = useSlotActivity('1h')
  const week = useSlotActivity('7d')
  const hardware = useHardware()
  const services = useServicesHealth()
  const agents = useAreaAgents()
  const agentList = agents.status === 'ok' ? agents.data : []
  const plugin = usePluginHealth(agentList)
  const hermes = services.services.find((s) => s.id === 'hermes')
  const engineState = services.pending ? 'unknown' : hermes ? (hermes.up ? 'up' : 'down') : 'unknown'
  return {
    slots: (slots.data ?? []).map((s) => ({ name: s.name, state: String(s.state ?? '') })),
    health: plugin.health,
    engine: { state: engineState },
    disk: { freeBytes: (hardware.data?.diskFreeMb ?? 0) * 1024 * 1024, totalBytes: (hardware.data?.diskTotalMb ?? 0) * 1024 * 1024 },
    tempC: num(power.data?.gpu_temp_c) ?? num(power.data?.cpu_temp_c),
    errors: Object.entries(hour.data?.slots ?? {}).map(([slot, h]) => ({
      slot,
      hourRequests: h.requests,
      hourErrors: h.errors,
      weekRequests: week.data?.slots[slot]?.requests ?? 0,
      weekErrors: week.data?.slots[slot]?.errors ?? 0,
    })),
  }
}
