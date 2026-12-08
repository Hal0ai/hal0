// Sample data for the 2.0 UI. Fictional names and documentation addresses only (box.example, 192.0.2.x).
import type { Agent, Bank, Install, MemoryItem, MergeView, PluginHealth, Project, Run, Session } from '../../api/v2/types'

const T = '2026-12-08T09:00:00Z'

const grants = (over: Partial<Agent['grants']> = {}): Agent['grants'] => ({
  slots: ['agent'],
  default_slot: 'agent',
  shared: 'read',
  private_read: true,
  private_write: true,
  tools: ['hal0-memory'],
  may_run: [],
  ...over,
})

export const AGENTS: Agent[] = [
  {
    name: 'hal0',
    kind: 'hermes-profile',
    created_at: T,
    grants: grants({
      slots: ['agent', 'code', 'img', 'fast', 'scratch'],
      shared: 'write',
      tools: ['hal0-admin', 'hal0-memory', 'images', 'files', 'web'],
      may_run: ['builder', 'scout', 'claude-code'],
    }),
  },
  { name: 'builder', kind: 'hermes-profile', created_at: T, grants: grants({ slots: ['code'], default_slot: 'code', tools: ['hal0-memory', 'files', 'terminal'] }) },
  { name: 'scout', kind: 'hermes-profile', created_at: T, grants: grants({ slots: ['fast'], default_slot: 'fast', tools: ['hal0-memory', 'web'] }) },
  { name: 'claude-code', kind: 'claude-code', created_at: T, grants: grants({ slots: ['code'], default_slot: 'code' }) },
]

export const INSTALLS: Install[] = [
  { id: 'inst-1', agent: 'claude-code', label: 'laptop', created_at: T, last_seen: '2026-12-08T11:40:00Z', revoked_at: null, memory_mode: 'hooks', via: 'plugin', has_model_key: true, fingerprint: 'a1b2', headless: false },
  { id: 'inst-2', agent: 'claude-code', label: 'build box', created_at: T, last_seen: null, revoked_at: null, memory_mode: 'tools-only', via: 'key', has_model_key: false, fingerprint: 'c3d4', headless: true },
]

export const SLOT_NAMES = ['agent', 'code', 'img', 'fast', 'scratch'] as const
export const UTILITY_SLOT_NAMES = ['stt', 'tts', 'embed', 'rerank'] as const

export const PROJECTS: Project[] = [
  { slug: 'website', name: 'website', path: '/srv/work/website', default_agent: 'builder', instructions: '', merge_mode: 'smart', judge_slot: 'fast', protected_paths: ['deploy/'], test_command: 'npm test', network_lockdown: false },
  { slug: 'launch', name: '2.0 launch', path: '/srv/work/launch', default_agent: 'hal0', instructions: '', merge_mode: 'smart', judge_slot: 'fast', protected_paths: [], test_command: null, network_lockdown: false },
  { slug: 'upkeep', name: 'Box upkeep', path: '/srv/work/upkeep', default_agent: 'hal0', instructions: '', merge_mode: 'smart', judge_slot: 'fast', protected_paths: [], test_command: null, network_lockdown: false },
  { slug: 'bench', name: 'Benchmarks', path: '/srv/work/bench', default_agent: 'builder', instructions: '', merge_mode: 'smart', judge_slot: 'fast', protected_paths: [], test_command: null, network_lockdown: false },
]

const run = (id: string, parent: string | null, agent: string, state: Run['state'], task: string): Run => ({
  id, parent_id: parent, root_id: 'run-4f2a', agent, install_id: null, project: 'website', slot: 'agent', task, writes: parent !== null,
  state, started_at: T, ended_at: state === 'done' ? '2026-12-08T09:05:00Z' : null, rich: true,
})

export const RUNS: Run[] = [
  run('run-4f2a', null, 'hal0', 'running', 'Tidy the landing page'),
  run('run-4f2b', 'run-4f2a', 'builder', 'done', 'Rewrite the header'),
  run('run-4f2c', 'run-4f2a', 'scout', 'running', 'Check the links'),
  run('run-4f2d', 'run-4f2a', 'builder', 'queued-for-swap', 'Update the footer'),
]

export const MERGE: MergeView = {
  state: 'needs-operator', reason: 'Touches a protected path', diff_stat: '3 files, +42 -7', tests: 'green',
  files: [{ path: 'src/header.html', added: 30, removed: 5, protected: false }, { path: 'deploy/site.conf', added: 12, removed: 2, protected: true }],
}

export const BANKS: Bank[] = [
  { id: 'shared', name: 'shared', kind: 'shared', agent: null, consolidation: true, memories: 128 },
  { id: 'private-hal0', name: 'hal0', kind: 'private', agent: 'hal0', consolidation: false, memories: 34 },
]

export const MEMORIES: MemoryItem[] = [
  { id: 'mem-1', text: 'The site deploys from the main branch.', bank: 'shared', tags: ['plan'], kind: 'fact', agent: 'hal0', install: null, run: 'run-4f2a', promoted_from: null, created_at: T },
]

export const PLUGIN_HEALTH: PluginHealth = { agent: 'hal0', pieces: { provider: 'ok', memory: 'ok', map: 'ok', runs: 'ok', events: 'ok' } }

/** The conversations, dated from now so the groups (today, yesterday, earlier this week, older) always fill. */
const ago = (days: number, hours = 0): string => new Date(Date.now() - days * 86_400_000 - hours * 3_600_000).toISOString()
export const SESSIONS: Session[] = [
  { id: 'sess-1', title: 'Pricing page with a monthly/yearly toggle', agent: 'hal0', project: 'website', updated_at: ago(0, 1) },
  { id: 'sess-2', title: 'Banner for the 2.0 forum post', agent: 'hal0', project: 'launch', updated_at: ago(1) },
  { id: 'sess-3', title: 'Quick: convert 180 W to amps at 230 V', agent: 'scout', project: null, updated_at: ago(1, 2) },
  { id: 'sess-4', title: 'Why did the code slot reload?', agent: 'hal0', project: 'upkeep', updated_at: ago(2) },
  { id: 'sess-5', title: 'Weekly memory tidy', agent: 'hal0', project: 'upkeep', updated_at: ago(3) },
  { id: 'sess-6', title: 'Draft the 2.0 release notes', agent: 'hal0', project: 'launch', updated_at: ago(2, 3) },
  { id: 'sess-7', title: 'Compare 8k and 64k context speed', agent: 'builder', project: 'bench', updated_at: ago(10) },
  { id: 'sess-8', title: 'Plan the Saturday benchmark run', agent: 'builder', project: 'bench', updated_at: ago(7) },
]

/** What this browser has pinned in the conversation list (the box does not store pins yet, #4501). */
export const SESSION_PREFS_SEED = { pinned: ['sess-1', 'sess-2'] }
