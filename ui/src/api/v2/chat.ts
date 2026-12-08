// Chat data hooks: the conversation list, one conversation with its turns, and the two rules
// that shape the chat surface (which slots a chat may use, and what the model behind a slot
// can see). Route names come from the shared contract; nothing here invents a path.
//
// The bucket names of `groupSessions` are keys, not words: the area turns them into labels from
// its own copy, so this module stays free of visible text.
import { V2 } from './endpoints'
import { useAreaMutation, useAreaQuery, type AreaQuery } from './index'
import type { Session, SlotLike } from './types'

/** One turn of a conversation. */
export interface Turn {
  id: string
  role: 'user' | 'agent'
  text: string
  agent?: string
  slot?: string
  model?: string
  tokens_per_s?: number
  seconds?: number
  run_id?: string
  files?: string[]
  image?: { url: string; name: string }
  /** What the turn did besides talk, when the route keeps it: tool steps and the memory it read and wrote. */
  rich?: Partial<Pick<RichState, 'steps' | 'recalled' | 'saved'>>
}

/** A conversation with the turns it holds. */
export interface SessionTurns {
  session: Session
  turns: Turn[]
}

export function useSessions(): AreaQuery<Session[]> {
  return useAreaQuery<Session[]>(['chat', 'sessions'], V2.sessions)
}

export function useSession(id: string | null): AreaQuery<SessionTurns> {
  const q = useAreaQuery<SessionTurns>(['chat', 'session', id], id ? V2.session(id) : V2.sessions)
  // No conversation open: nothing to read. The list request above answers 200 and is harmless.
  if (id === null) return { status: 'loading' }
  return q
}

export function useRenameSession() {
  return useAreaMutation<{ id: string; title: string }, Session>('PATCH', (b) => V2.session(b.id), {
    invalidate: [
      ['chat', 'sessions'],
      ['chat', 'session'],
    ],
  })
}

export function useDeleteSession() {
  return useAreaMutation<{ id: string }, unknown>('DELETE', (b) => V2.session(b.id), {
    invalidate: [
      ['chat', 'sessions'],
      ['chat', 'session'],
    ],
  })
}

/** A group of conversations. `key` names the bucket; the area supplies the label. */
export interface SessionGroup {
  key: string
  rows: Session[]
}

const DAY_MS = 86_400_000

function startOfDay(d: Date): number {
  return new Date(d.getFullYear(), d.getMonth(), d.getDate()).getTime()
}

/** Monday of the week the day falls in. */
function startOfWeek(d: Date): number {
  return startOfDay(d) - ((d.getDay() + 6) % 7) * DAY_MS
}

/**
 * Buckets the conversations for the list: by day (today, yesterday, earlier this week, older),
 * by project (the slug, empty for none) or by agent (the agent name).
 */
export function groupSessions(list: Session[], by: 'date' | 'project' | 'agent', now: Date): SessionGroup[] {
  if (by === 'date') {
    const today = startOfDay(now)
    const buckets: SessionGroup[] = [
      { key: 'today', rows: [] },
      { key: 'yesterday', rows: [] },
      { key: 'week', rows: [] },
      { key: 'older', rows: [] },
    ]
    for (const s of list) {
      const t = Date.parse(s.updated_at)
      const day = Number.isFinite(t) ? startOfDay(new Date(t)) : 0
      if (day === today) buckets[0].rows.push(s)
      else if (day === today - DAY_MS) buckets[1].rows.push(s)
      else if (day >= startOfWeek(now)) buckets[2].rows.push(s)
      else buckets[3].rows.push(s)
    }
    return buckets.filter((b) => b.rows.length > 0)
  }
  const groups = new Map<string, Session[]>()
  for (const s of list) {
    const key = by === 'project' ? s.project ?? '' : s.agent
    const rows = groups.get(key)
    if (rows) rows.push(s)
    else groups.set(key, [s])
  }
  return [...groups.entries()].map(([key, rows]) => ({ key, rows }))
}

/**
 * The slots a chat may use. The backend types a slot after the class of model it holds
 * (src/hal0/model_fit.py:20-26), and only `llm` is a chat model; embedding, reranking,
 * transcription, text to speech and image slots are features, never a chat target.
 */
export const CHAT_SLOT_TYPES: readonly string[] = ['llm', 'chat']

export function chatSlots(slots: SlotLike[]): SlotLike[] {
  return slots.filter((s) => CHAT_SLOT_TYPES.includes(s.type))
}

/**
 * The slot payload carries the capability labels of the model it holds
 * (src/hal0/slot_view/__init__.py:274-293). `vision` is the modality name
 * (src/hal0/model_meta/modality.py:33), so a slot sees images only when its model says so.
 */
export const VISION_LABEL = 'vision'

export function canSee(slot: SlotLike): boolean {
  const labels = (slot as { labels?: unknown }).labels
  return Array.isArray(labels) && labels.includes(VISION_LABEL)
}
