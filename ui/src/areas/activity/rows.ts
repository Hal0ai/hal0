import { useQueries } from '@tanstack/react-query'
import { apiGet } from '../../api/client'
import { useHardware, type Hardware } from '../../api/hooks/useHardware'
import { useServicesHealth } from '../../api/hooks/useServicesHealth'
import { useSlots, type Slot } from '../../api/hooks/useSlots'
import { useStatsHardware, type StatsHardware } from '../../api/hooks/useStatsHardware'
import { useStatsPower, type StatsPower } from '../../api/hooks/useStatsPower'
import { useSystemStats, type SystemStats } from '../../api/hooks/useSystemStats'
import { useThroughputHistory, type ThroughputHistory } from '../../api/hooks/useThroughputHistory'
import { V2, useAreaQuery } from '../../api/v2'
import type { Agent, PluginHealth } from '../../api/v2/types'
import type { Tone } from '../../ui'
import { COPY } from './copy'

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
  /** The reading as a number, for the trail; null when the sensor is absent. */
  raw: number | null
  points: number[]
}

export interface HardwareInput {
  stats: StatsHardware | undefined
  power: StatsPower | null
  throughput: ThroughputHistory | null
  hardware: Hardware | undefined
}

const num = (v: unknown): number | null => (typeof v === 'number' && Number.isFinite(v) ? v : null)

const pct = (v: number | null) => (v === null ? '' : `${Math.round(v)} %`)
const celsius = (v: number | null) => (v === null ? '' : `${Math.round(v)} C`)
const watts = (v: number | null) => (v === null ? '' : `${Math.round(v)} W`)
const gb = (v: number | null) => (v === null ? '' : `${v.toFixed(1)} GB`)

export function hardwareRows(input: HardwareInput): HardwareRow[] {
  const stats = input.stats
  const power = input.power
  const samples = input.throughput?.samples ?? []
  const speed = samples.length > 0 ? (num(samples[samples.length - 1]?.total_tps) ?? null) : null
  const points = samples.map((s) => num(s.total_tps) ?? 0)
  const memory = stats?.memory
  const diskMb = num(input.hardware?.diskFreeMb)
  // The route returns utilisation as a 0..1 fraction (hardware.py gpu_util, cpu_util).
  const frac = (v: unknown) => {
    const n = num(v)
    return n === null ? null : n * 100
  }
  const gpu = frac(stats?.gpu_util)
  const cpu = frac(stats?.cpu_util)
  const npu = frac(stats?.npu_util)
  const free = num(memory?.ram.free_gb)
  const temp = num(power?.gpu_temp_c) ?? num(power?.cpu_temp_c)
  const watt = num(power?.gpu_power_w)
  const disk = diskMb === null ? null : diskMb / 1024
  return [
    { key: 'gpu', metric: COPY.label.gpu, value: pct(gpu), raw: gpu, points: [] },
    { key: 'cpu', metric: COPY.label.cpu, value: pct(cpu), raw: cpu, points: [] },
    { key: 'npu', metric: COPY.label.npu, value: pct(npu), raw: npu, points: [] },
    { key: 'memory', metric: COPY.label.memoryFree, value: gb(free), raw: free, points: [] },
    { key: 'temp', metric: COPY.label.temperature, value: celsius(temp), raw: temp, points: [] },
    { key: 'power', metric: COPY.label.power, value: watts(watt), raw: watt, points: [] },
    { key: 'disk', metric: COPY.label.disk, value: gb(disk), raw: disk, points: [] },
    { key: 'speed', metric: COPY.label.speed, value: speed === null ? '' : `${speed.toFixed(0)} tok/s`, raw: speed, points },
  ]
}

/** One slot that is answering. */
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
    .filter((s) => LOADED_SLOT_STATES.has(String(s.state ?? '').toLowerCase()))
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
export function usePluginHealth(agents: Agent[]): { health: PluginHealth[]; missing: boolean } {
  const queries = useQueries({
    queries: agents.map((a) => ({
      queryKey: ['activity', 'plugin-health', a.name],
      queryFn: () => apiGet<PluginHealth>(V2.pluginHealth(a.name)),
      retry: false,
    })),
  })
  const health: PluginHealth[] = []
  let missing = agents.length > 0
  queries.forEach((q, i) => {
    const agent = agents[i]
    if (!agent) return
    if (q.data) {
      missing = false
      health.push(q.data)
    }
  })
  return { health, missing }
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
  disk: { freeBytes: number }
} {
  const slots = useSlots()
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
    disk: { freeBytes: (hardware.data?.diskFreeMb ?? 0) * 1024 * 1024 },
  }
}
