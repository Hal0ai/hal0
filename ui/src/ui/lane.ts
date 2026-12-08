import './lane.css'

/** Lanes colour a slot everywhere it shows: chips, cords, plugs, memory bars, caller tiles. */
const SLOT_LANES = ['agent', 'code', 'img', 'memory', 'fast', 'scratch', 'stt', 'tts', 'embed', 'rerank'] as const

/** The lane of a slot is its name's, never its model's. Names without a lane share one grey. */
export function laneOf(slot: string): string {
  return (SLOT_LANES as readonly string[]).includes(slot) ? slot : 'other'
}

/** An agent's tile takes a lane colour of its own: hal0 amber, builder blue, scout orange, the rest by name. */
const AGENT_LANES: Record<string, string> = { hal0: 'hal0', builder: 'code', scout: 'fast', 'claude-code': 'other' }
const AGENT_POOL = ['agent', 'img', 'scratch', 'memory'] as const

export function agentLane(name: string): string {
  if (AGENT_LANES[name]) return AGENT_LANES[name]
  let h = 0
  for (const c of name) h = (h * 31 + c.charCodeAt(0)) % AGENT_POOL.length
  return AGENT_POOL[h]
}
