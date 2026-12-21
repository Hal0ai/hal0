// 2.0 data types. Shapes follow the backend slice-1 plan; names marked proposed in endpoints.ts may still move.
import type { Slot } from '../hooks/useSlots'

export type SlotLike = Slot

export type AgentKind = 'hermes-profile' | 'claude-code' | 'codex' | 'oh-my-pi' | 'generic-mcp'

export interface Grants {
  slots: string[]
  default_slot: string
  shared: 'none' | 'read' | 'write'
  private_read: boolean
  private_write: boolean
  tools: string[]
  may_run: string[]
}

export interface Agent {
  name: string
  kind: AgentKind
  grants: Grants
  created_at: string
  /** The agent's own standing instructions, when the server gives them. */
  instructions?: string
}

export interface Install {
  id: string
  agent: string
  label: string
  created_at: string
  last_seen: string | null
  revoked_at: string | null
  memory_mode: 'hooks' | 'tools-only'
  via: 'plugin' | 'signin' | 'key'
  has_model_key: boolean
  fingerprint: string
  headless: boolean
}

export type RunState = 'queued' | 'queued-for-swap' | 'running' | 'waiting-approval' | 'done' | 'failed' | 'cancelled'

export interface Run {
  id: string
  parent_id: string | null
  root_id: string
  agent: string
  install_id: string | null
  project: string | null
  slot: string
  task: string
  writes: boolean
  state: RunState
  started_at: string | null
  ended_at: string | null
  rich: boolean
  /** Set while the run waits for an answer; the run's state stays 'running'. */
  pending_question?: { text: string; asked_at: string | null } | null
  /** The branch the run was cut from, when the backend says. The merge target is the same branch. */
  base?: string
  /** Why a queued or swapping run is waiting for a slot, naming the run or slot ahead. */
  queue_reason?: string
}

export interface RunTreeNode extends Run {
  children: Run[]
}

export interface ApprovalRequest {
  id: string
  run_id: string
  root_run_id: string
  agent: string
  summary: string
  tool: string
  /** What the call will run. Older servers send none. */
  args?: Record<string, unknown>
  /** Argument names that pick what the call acts on; shown first and in full. */
  target_args?: string[]
  /** Who a memory call runs as; absent when the call is not a memory call. */
  runs_as?: { identity: string; private: boolean } | null
  created_at: string
  state: 'pending' | 'approved' | 'denied'
  /** `operator` (answered in hal0), `auto` (the auto-approve switch) or `hermes` (answered where the agent runs); null while pending. */
  decided_by?: string | null
  decided_at?: string | null
  /** What happened to an approved call: `executed`, or `failed` with `error` (1.9 queue states). Absent until the server reports it. */
  outcome?: 'executed' | 'failed' | null
  error?: string | null
}

export type MergeMode = 'manual' | 'smart' | 'auto'

export interface Project {
  slug: string
  name: string
  path: string
  default_agent: string
  instructions: string
  merge_mode: MergeMode
  judge_slot: string | null
  protected_paths: string[]
  test_command: string | null
  network_lockdown: boolean
}

export interface DiffFile {
  path: string
  added: number
  removed: number
  protected: boolean
}

export type MergeView =
  | { state: 'needs-operator'; reason: string; diff_stat: string; tests: 'green' | 'red' | 'none'; files: DiffFile[] }
  | { state: 'merged'; sha: string; undo_tag: string; mode: MergeMode }
  | { state: 'denied'; reason: string }
  | { state: 'declined' }
  | { state: 'undone' }

export interface Bank {
  id: string
  name: string
  kind: 'shared' | 'private'
  agent: string | null
  consolidation: boolean
  memories: number
}

/** One memory as the engine lists it (see engine-shapes.json). The kind is the engine's fact type. */
export interface MemoryItem {
  id: string
  text: string
  bank: string
  tags: string[]
  /** `fact` is the engine's `world`, `event` its `experience`, `learned` its `observation` (a summary consolidation wrote). */
  kind: 'fact' | 'event' | 'learned'
  /** Who wrote it: the `agent:` tag. */
  agent: string
  /** Which hook or tool saved it (`metadata.source`), or an empty string. */
  source?: string
  /** `kind:durable` or `kind:ephemeral` tag; null when the writer set neither. */
  durable?: boolean | null
  /** Ids of the memories a `learned` summary was built from. */
  sources?: string[]
  /** The engine marks a wrong memory `invalidated`. */
  state?: 'valid' | 'invalidated'
  /** The names the engine found in the text (`entities`, a comma list on the row). */
  entities?: string[]
  /** When it was said (`mentioned_at`). */
  created_at: string
  /** The document it was extracted from (`document_id`), or an empty string. */
  document_id?: string
  /** Why it was recalled, and how well it matched (0 to 1); present on a recalled item only. */
  why?: string
  score?: number
}

export interface PluginHealth {
  agent: string
  pieces: Record<'provider' | 'memory' | 'map' | 'runs' | 'events', 'ok' | 'degraded'>
  /** 'not_listed': hal0 did not answer when the plugin loaded, so the agent has no operator tools yet. */
  granted_tools?: 'listed' | 'not_listed'
}

export interface Session {
  id: string
  title: string
  agent: string
  project: string | null
  updated_at: string
}

export type RunEvent =
  | { seq: number; type: 'text.delta'; run_id: string; text: string }
  | { seq: number; type: 'tool.started'; run_id: string; tool_id: string; name: string; summary: string; args?: string }
  | { seq: number; type: 'tool.completed'; run_id: string; tool_id: string; duration_ms: number; ok: boolean; output?: string; skipped?: boolean }
  | { seq: number; type: 'memory.recalled' | 'memory.saved'; run_id: string; items: MemoryItem[] }
  | { seq: number; type: 'memory.save_blocked'; run_id: string; reason: string }
  | { seq: number; type: 'question.request'; run_id: string; text: string; asked_at: string; request_id: string }
  | { seq: number; type: 'question.answered'; run_id: string; request_id: string; answered_by: 'operator' | 'parent' | 'hermes'; answered_at: string }
  | { seq: number; type: 'approval.request' | 'approval.decided'; run_id: string; approval: ApprovalRequest }
  | { seq: number; type: 'run.state'; run_id: string; run: Run }
  | { seq: number; type: 'image.generated'; run_id: string; url: string; alt: string }
  | { seq: number; type: 'merge.changed'; run_id: string; merge: MergeView }
  | { seq: number; type: 'run.completed'; run_id: string; output: string }

export interface Step {
  tool_id: string
  name: string
  summary: string
  state: 'running' | 'ok' | 'failed'
  duration_ms: number | null
  /** What the tool was called with, one short line. */
  args?: string
  /** What it printed, cut at 2 KB by hal0. */
  output?: string
  skipped?: boolean
}

export interface RichState {
  steps: Step[]
  recalled: MemoryItem[]
  saved: MemoryItem[]
  saveBlocked: string | null
  approvals: ApprovalRequest[]
  children: Run[]
  images: { url: string; alt: string }[]
  merge: MergeView | null
  lastSeq: number
}

export interface RunStream {
  text: string
  rich: RichState
  mode: 'rich' | 'plain'
  run: Run | null
  status: 'idle' | 'streaming' | 'done' | 'failed'
}
