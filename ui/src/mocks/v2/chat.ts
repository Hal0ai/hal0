// Chat fixtures: the slots a chat may use, the conversations with their turns, and the sample
// run events the thread replays. Fictional names and documentation addresses only.
import { V2 } from '../../api/v2/endpoints'
import type { Turn } from '../../api/v2/chat'
import { PRICING_SESSION, isPricingState, pricingSession, pricingTurns } from './pricing-turn'
import type { RunEvent, Session } from '../../api/v2/types'
import { MEMORIES } from './fixtures'
import type { MockHandler, MockReply } from './handlers'

/**
 * The slots of the box. `type` is the slot class the backend derives from the model it holds
 * (src/hal0/model_fit.py:20-26); `labels` are the capability labels of that model
 * (src/hal0/slot_view/__init__.py:274-293). Only a `llm` slot is a chat target.
 */
export const CHAT_SLOTS: Record<string, unknown>[] = [
  { name: 'agent', type: 'llm', labels: ['chat'], model: 'qwen3.8-27b-q4_k_m', state: 'loaded', device: 'gpu-rocm' },
  { name: 'code', type: 'llm', labels: ['chat', 'vision'], model: 'qwen3.8-coder-27b-q4_k_m', state: 'loaded', device: 'gpu-vulkan' },
  { name: 'img', type: 'image', labels: ['image'], model: 'flux-1-dev', state: 'loaded', device: 'gpu-rocm' },
  { name: 'fast', type: 'llm', labels: ['chat'], model: 'qwen3.8-4b-q4_k_m', state: 'loaded', device: 'gpu-rocm' },
  { name: 'scratch', type: 'llm', labels: ['chat'], model: 'qwen3.8-4b-q4_k_m', state: 'unloaded', device: 'cpu' },
  { name: 'stt', type: 'transcription', labels: ['asr'], model: 'whisper-base', state: 'loaded', device: 'cpu' },
  { name: 'tts', type: 'tts', labels: ['tts'], model: 'kokoro-82m', state: 'loaded', device: 'cpu' },
  { name: 'embed', type: 'embedding', labels: ['embed'], model: 'bge-m3', state: 'loaded', device: 'cpu' },
  { name: 'rerank', type: 'reranking', labels: ['rerank'], model: 'bge-reranker-v2', state: 'loaded', device: 'cpu' },
]

/** Extra conversations with the long values, for the alignment check. */
export const LONG_SESSIONS: Session[] = [
  {
    id: 'sess-long',
    title: 'Pricing page with a monthly and yearly toggle, copy and tests',
    agent: 'builder',
    project: 'website',
    updated_at: '2026-12-08T09:40:00Z',
  },
]

/** The turns of each conversation. */
export const TURNS: Record<string, Turn[]> = {
  'sess-1': [
    { id: 'turn-1', role: 'user', text: 'Tidy the landing page' },
    {
      id: 'turn-2',
      role: 'agent',
      text: 'I saved the plan to the shared bank and split the work three ways on branch hal0/run-4f2a.',
      agent: 'hal0',
      slot: 'agent',
      model: 'qwen3.8-27b-q4_k_m',
      tokens_per_s: 31,
      seconds: 9.2,
      run_id: 'run-4f2a',
    },
  ],
  'sess-long': [
    { id: 'turn-3', role: 'user', text: 'Build the pricing page with a monthly and yearly toggle' },
    {
      id: 'turn-4',
      role: 'agent',
      text: 'The page is built and the tests pass. The merge is waiting for you.',
      agent: 'builder',
      slot: 'code',
      model: 'qwen3.8-coder-27b-q4_k_m',
      tokens_per_s: 57,
      seconds: 41.4,
      run_id: 'run-4f2a',
    },
  ],
}

/** The events of the sample run, in order. The thread replays them until lane R's stream lands. */
export const RUN_EVENTS: RunEvent[] = [
  { seq: 1, type: 'text.delta', run_id: 'run-4f2a', text: 'I saved the plan to the shared bank ' },
  { seq: 2, type: 'text.delta', run_id: 'run-4f2a', text: 'and split the work three ways on branch hal0/run-4f2a.' },
  {
    seq: 3,
    type: 'tool.started',
    run_id: 'run-4f2a',
    tool_id: 'tool-1',
    name: 'hal0-memory.save',
    summary: 'plan for run-4f2a in the shared bank',
    args: 'bank=shared, kind=plan',
  },
  {
    seq: 4,
    type: 'tool.completed',
    run_id: 'run-4f2a',
    tool_id: 'tool-1',
    duration_ms: 600,
    ok: true,
    output: 'saved 1 memory to the shared bank',
  },
  { seq: 5, type: 'memory.recalled', run_id: 'run-4f2a', items: MEMORIES.slice(0, 1) },
  { seq: 6, type: 'memory.saved', run_id: 'run-4f2a', items: MEMORIES.slice(0, 1) },
  { seq: 7, type: 'run.completed', run_id: 'run-4f2a', output: 'I saved the plan to the shared bank and split the work three ways on branch hal0/run-4f2a.' },
]

const ok = (body: unknown): MockReply => ({ status: 200, body })
const missing = (): MockReply => ({ status: 404, body: { error: { code: 'not_found', message: 'Not found' } } })
const rx = (p: string) => new RegExp(`^${p.replace(/[.]/g, '\\.')}$`)
const SESSION_ID = '([^/]+)'

export const handlers: MockHandler[] = [
  {
    // The kept slot list. The chat surface needs the slots and the capability labels of the
    // model behind them; the slot area has its own view of the same route.
    method: 'GET',
    path: rx('/api/slots'),
    reply: (_req, s) => ok(s.variant === 'empty' ? [] : CHAT_SLOTS),
  },
  {
    // The status route answers the same slots for the callers that read it first.
    method: 'GET',
    path: rx('/api/status'),
    reply: (_req, s) => ok({ slots: s.variant === 'empty' ? [] : CHAT_SLOTS }),
  },
  {
    method: 'GET',
    path: rx(V2.sessions),
    reply: (_req, s) => ok({ sessions: s.variant === 'long' ? [...s.sessions, ...LONG_SESSIONS] : s.sessions }),
  },
  {
    method: 'GET',
    path: new RegExp(`^/api/chat/sessions/${SESSION_ID}$`),
    reply: (req, s) => {
      const id = decodeURIComponent(req.url.pathname.split('/')[4] ?? '')
      if (isPricingState(s.variant) && id === PRICING_SESSION) return ok({ session: s.sessions.find((x) => x.id === id) ?? pricingSession(), turns: pricingTurns(s.variant) })
      const all = s.variant === 'long' ? [...s.sessions, ...LONG_SESSIONS] : s.sessions
      const session = all.find((x) => x.id === id)
      if (!session) return missing()
      const turns = TURNS[session.id] ?? []
      return ok({ session, turns })
    },
  },
]

/** The long variant is picked by `state.variant`; this alias keeps the area's declared shape. */
export const long: MockHandler[] = handlers
