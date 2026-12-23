import { V2 } from '../../api/v2/endpoints'
import type { MockHandler, MockState } from './handlers'

/**
 * The settings area's routes. The kept settings, update, secret, auth, hardware and
 * service-health routes the area reads, plus the long variant (Review Focus 2): the same
 * routes with values long enough to show the grid at its worst.
 */
interface SettingsFixture {
  config: Record<string, unknown>
  secrets: { name: string; set: boolean; masked: string; updated_at: string; protected?: boolean }[]
  channel: string
  job: { id: string; state: string; channel: string; version: string | null; created_at: number; updated_at: number; error: string | null; error_code?: string | null } | null
  jobReads: number
  requireAuth: boolean
  signedIn: boolean
}

const NOW = '2026-12-08T09:00:00Z'

const fixtures = new WeakMap<MockState, SettingsFixture>()

const fixture = (s: MockState): SettingsFixture => {
  let f = fixtures.get(s)
  if (!f) {
    f = {
      config: {
        meta: { schema_version: 3 },
        network: { public_url: null, extra_origins: [] },
        security: { require_auth: true },
        telemetry: { channel: 'stable', enabled: false },
        models: { store: '/srv/hal0/models', roots: ['/srv/hal0/models'] },
      },
      secrets: [
        { name: 'model-download-token', set: true, masked: '••••1234', updated_at: NOW },
        { name: 'provider-key-anthropic', set: true, masked: '••••abcd', updated_at: '2026-11-24T09:00:00Z' },
      ],
      channel: 'stable',
      job: null,
      jobReads: 0,
      requireAuth: true,
      signedIn: true,
    }
    fixtures.set(s, f)
  }
  return f
}

const isLong = (s: MockState): boolean => s.variant === 'long'

const ok = (body: unknown) => ({ status: 200, body })
const rx = (p: string) => new RegExp(`^${p.replace(/[.]/g, '\\.')}$`)
const ID = '([^/]+)'
const asObj = (b: unknown) => (b && typeof b === 'object' ? (b as Record<string, unknown>) : {})

const APPLY_PLAN = {
  apply_classes: ['immediate', 'service-restart', 'manual-restart'],
  registry: {
    'network.public_url': { apply_class: 'immediate', services: [] },
    'network.extra_origins': { apply_class: 'immediate', services: [] },
    'security.require_auth': { apply_class: 'immediate', services: [] },
    'telemetry.channel': { apply_class: 'immediate', services: [] },
    'models.store': { apply_class: 'service-restart', services: ['slots'] },
    'slots.publish_host': { apply_class: 'service-restart', services: ['slots'] },
  },
}

const field = (
  path: string,
  group: string,
  label: string,
  description: string,
  type: string,
  current: unknown,
  apply_class: string,
  services: string[],
  extra: Record<string, unknown> = {},
) => ({
  path,
  group,
  label,
  description,
  type,
  enum: null,
  constraints: {},
  default: null,
  current,
  secret: false,
  apply_class,
  services,
  live_target: null,
  ...extra,
})

const fields = () => [
  field('network.public_url', 'network', 'Public address', 'The address people use from outside.', 'string', null, 'immediate', []),
  field('network.extra_origins', 'network', 'Allowed origins', 'Other browser origins allowed to change things.', 'string[]', [], 'immediate', []),
  field('security.require_auth', 'security', 'Sign-in required', 'Anyone opening the dashboard signs in first.', 'boolean', true, 'immediate', []),
  field('telemetry.channel', 'telemetry', 'Channel', 'Which builds this box offers.', 'enum', 'stable', 'immediate', [], {
    enum: ['stable', 'preview', 'nightly'],
    default: 'stable',
  }),
  field('models.store', 'models', 'Model folder', 'Where the model files live.', 'string', '/srv/hal0/models', 'service-restart', ['slots']),
]

const hardware = (s: MockState) => ({
  hostname: 'hal0',
  uptime_s: 864_000,
  kernel: 'Linux version 7.0.14 (root@box)',
  distro: 'Debian 13',
  cpu_model: isLong(s) ? 'Sixteen core desktop processor with a very long marketing name' : 'Desktop CPU, 16 cores',
  cpu_cores: 16,
  cpu_threads: 32,
  ram_total_mb: 131_072,
  ram_available_mb: 65_536,
  gpu_name: isLong(s) ? 'Integrated graphics with a very long device description' : 'Integrated GPU',
  gpu_display_name: 'Radeon Graphics',
  gpu_vendor: 'amd',
  gpus: [{ name: 'Radeon Graphics', vendor: 'amd', compute_capable: true, vulkan_capable: true }],
  npu: { present: true, vendor: 'amd', name: 'XDNA 2', driver: 'amdxdna', columns: 16, ctx: 4096 },
  memory_kind: 'unified',
})

const serviceHealth = (s: MockState) => ({
  services: [
    { id: 'hal0-api', name: 'hal0 API', up: true, state: 'up', detail: isLong(s) ? 'Answering in 9 ms on every request' : 'Answering in 9 ms', url: null, stat: { label: 'Version', value: '2.0.2' } },
    { id: 'memory', name: 'Memory', up: true, state: 'up', detail: 'Answered a test recall', url: null, stat: { label: 'Bank', value: 'shared' } },
    { id: 'agent-runtime', name: 'Agent runtime', up: true, state: 'up', detail: 'On an older build than the one installed', url: null, stat: { label: 'Build', value: '2.0.1' } },
    { id: 'slot-images', name: 'Slot images', up: false, state: 'down', detail: 'One image failed to pull', url: null, stat: null },
  ],
})

const exposure = {
  classes: ['open', 'client', 'admin'],
  rules: [
    { label: 'Sign-in status', auth_class: 'open', methods: ['GET'], pattern: '/api/auth/status', kind: 'exact' },
    { label: 'Agents', auth_class: 'admin', methods: ['GET', 'POST'], pattern: '/api/agents', kind: 'prefix' },
  ],
  open_allowlist: [{ method: 'GET', path: '/api/auth/status' }],
}

const profiles = (s: MockState) =>
  s.variant === 'long'
    ? [{ name: 'a profile with a very long name that has to be cut', engine: 'llama.cpp', device: 'Vulkan' }]
    : [{ name: 'default', engine: 'llama.cpp', device: 'Vulkan' }]

const modelStore = (s: MockState) => ({
  store: '/srv/hal0/models',
  effective: '/srv/hal0/models',
  fallback_active: false,
  pull_root_legacy: '/srv/hal0/models',
  current_state: {
    path: '/srv/hal0/models',
    exists: true,
    is_dir: true,
    readable: true,
    writable: true,
    files_count: 1284,
    size_bytes: 442_341_888_000,
    free_bytes: 1_441_792_881_152,
  },
  suggestions: [
    { path: '/srv/hal0/models', exists: true, is_dir: true, readable: true, writable: true, files_count: 1284, size_bytes: 442_341_888_000, free_bytes: 1_441_792_881_152, is_current: true },
    {
      path: isLong(s) ? '/srv/a-very-long-disk-name-that-needs-cutting/models' : '/srv/fast/models',
      exists: true,
      is_dir: true,
      readable: true,
      writable: true,
      files_count: 0,
      size_bytes: 0,
      free_bytes: 210_000_000_000,
      is_current: false,
    },
  ],
})

export const handlers: MockHandler[] = [
  { method: 'GET', path: rx('/api/settings'), reply: (_r, s) => ok(fixture(s).config) },
  {
    method: 'PUT',
    path: rx('/api/settings'),
    reply: (r, s) => {
      const f = fixture(s)
      f.config = { ...f.config, ...asObj(r.body) }
      return ok(f.config)
    },
  },
  { method: 'GET', path: rx('/api/settings/apply-plan'), reply: () => ok(APPLY_PLAN) },
  { method: 'GET', path: rx('/api/settings/fields'), reply: () => ok({ fields: fields() }) },
  {
    method: 'POST',
    path: rx('/api/settings/network'),
    reply: (r, s) => {
      const f = fixture(s)
      const body = asObj(r.body)
      f.config = {
        ...f.config,
        network: {
          ...(f.config.network as Record<string, unknown>),
          ...(body.public_url !== undefined ? { public_url: body.public_url } : {}),
          ...(body.add_origins || body.remove_origins
            ? { extra_origins: [...((f.config.network as Record<string, unknown>).extra_origins as string[] ?? [])] }
            : {}),
        },
      }
      return ok(f.config)
    },
  },
  { method: 'GET', path: rx('/api/settings/models/store'), reply: (_r, s) => ok(modelStore(s)) },
  {
    method: 'POST',
    path: rx('/api/settings/models/store'),
    reply: (r, s) => {
      const f = fixture(s)
      const body = asObj(r.body)
      const path = String(body.path ?? '')
      const target = f.config.models as Record<string, unknown>
      f.config = { ...f.config, models: { ...target, store: path } }
      return ok({ status: 'ok', config: f.config, state: modelStore(s), migration: null })
    },
  },
  {
    method: 'POST',
    path: rx('/api/settings/models/store/migrate'),
    reply: (_r, s) => ok({ status: 'ok', config: fixture(s).config, state: modelStore(s), migration: { source: '/srv/hal0/models', target: '/srv/hal0/models', moved: [], failed: [] } }),
  },
  {
    method: 'GET',
    path: rx('/api/updates/components'),
    reply: () =>
      ok({
        pending: 0,
        components: [
          { id: 'hermes', name: 'Hermes', kind: 'venv', service_id: null, installed: '0.9.2', pinned: '0.9.2', pin_label: null, override: null, status: 'converged', error: null, remedy: null, note: null, ts: 1, detail: [{ image: 'hermes', key: 'hermes' }] },
        ],
      }),
  },
  { method: 'GET', path: rx('/api/updates/slot-drift'), reply: () => ok({ count: 0, slots: [] }) },
  {
    method: 'GET',
    path: rx('/api/updates/state'),
    reply: (_r, s) => {
      const f = fixture(s)
      return ok({
        hal0:
          s.variant === 'withdrawn'
            ? { current: '2.0.2', available: null, channel: f.channel, revoked: true, revoked_version: '2.0.3', revoked_reason: 'Broke the installer' }
            : { current: '2.0.2', available: '2.0.3', channel: f.channel },
        flm: { current: '0.9.43', source: 'toolbox-image' },
        autoCheck: true,
      })
    },
  },
  { method: 'GET', path: rx('/api/updates/check'), reply: (_r, s) => ok({ version: '2.0.3', available: '2.0.3', channel: fixture(s).channel }) },
  {
    method: 'POST',
    path: rx('/api/updates/apply'),
    reply: (_r, s) => {
      const f = fixture(s)
      f.job = { id: 'job-1', state: 'queued', channel: f.channel, version: '2.0.3', created_at: 0, updated_at: 0, error: null }
      f.jobReads = 0
      return ok(f.job)
    },
  },
  {
    method: 'GET',
    path: new RegExp(`^/api/updates/status/${ID}$`),
    reply: (_r, s) => {
      const f = fixture(s)
      if (!f.job) return { status: 404, body: { error: { code: 'not_found', message: 'Not found' } } }
      f.jobReads += 1
      f.job = { ...f.job, state: f.jobReads > 1 ? 'applied' : 'running', updated_at: f.jobReads }
      return ok(f.job)
    },
  },
  { method: 'POST', path: rx('/api/updates/rollback'), reply: (_r, s) => ok({ rolled_back: true, channel: fixture(s).channel, running_version: '2.0.2', restart_required: true }) },
  { method: 'GET', path: rx('/api/updates/channel'), reply: (_r, s) => ok({ channel: fixture(s).channel }) },
  {
    method: 'PUT',
    path: rx('/api/updates/channel'),
    reply: (r, s) => {
      const f = fixture(s)
      f.channel = String(asObj(r.body).channel ?? f.channel)
      return ok({ channel: f.channel })
    },
  },
  { method: 'GET', path: rx(V2.secrets), reply: (_r, s) => ok({ secrets: fixture(s).secrets }) },
  {
    method: 'PUT',
    path: new RegExp(`^/api/secrets/${ID}$`),
    reply: (r, s) => {
      const f = fixture(s)
      const name = decodeURIComponent(r.url.pathname.split('/').pop() ?? '')
      const existing = f.secrets.find((x) => x.name === name)
      if (existing) Object.assign(existing, { set: true, masked: '••••••••', updated_at: NOW })
      else f.secrets.push({ name, set: true, masked: '••••••••', updated_at: NOW, protected: false })
      return { status: 204, body: null }
    },
  },
  {
    method: 'DELETE',
    path: new RegExp(`^/api/secrets/${ID}$`),
    reply: (r, s) => {
      const f = fixture(s)
      const name = decodeURIComponent(r.url.pathname.split('/').pop() ?? '')
      f.secrets = f.secrets.filter((x) => x.name !== name)
      return { status: 204, body: null }
    },
  },
  { method: 'GET', path: rx('/api/hardware'), reply: (_r, s) => ok(hardware(s)) },
  { method: 'GET', path: rx('/api/services'), reply: () => ok({ services: [], mdns: { available: true, hostname: 'hal0.local', base_advertised: false, advertised: [] } }) },
  { method: 'POST', path: rx('/api/doctor/bundle'), reply: () => ok({ mock: 'diagnostics bundle' }) },
  {
    method: 'GET',
    path: rx('/api/doctor'),
    reply: () =>
      ok({
        verdict: 'warn',
        diagnoses: [
          { id: 'HAL0-API-UP', severity: 'info', confidence: 'high', summary: 'The API answers', detail: '', fixable: false, evidence: [], next_steps: [] },
          {
            id: 'HAL0-SLOT-IMAGES',
            severity: 'warn',
            confidence: 'high',
            summary: 'One slot image failed to pull',
            detail: 'The image stays out of date until it pulls.',
            fixable: false,
            evidence: [{ kind: 'text', summary: 'pull failed', data: {} }],
            next_steps: [{ kind: 'command', label: 'Run: hal0 update', target: 'hal0 update' }],
          },
        ],
      }),
  },
  {
    method: 'POST',
    path: new RegExp(`^/api/services/${ID}/action$`),
    reply: (r) => {
      const id = decodeURIComponent(r.url.pathname.split('/')[3] ?? '')
      const body = (r.body ?? {}) as { action?: string }
      return ok({ id, unit: `hal0-${id}.service`, action: body.action ?? '', ok: true, active: body.action !== 'stop', message: 'done' })
    },
  },
  { method: 'GET', path: rx('/api/services/health'), reply: (_r, s) => ok(serviceHealth(s)) },
  { method: 'GET', path: rx('/api/profiles'), reply: (_r, s) => ok(profiles(s)) },
  {
    method: 'POST',
    path: new RegExp(`^/api/identity/installs/${ID}/rotate$`),
    reply: (r, s) => {
      const id = decodeURIComponent(r.url.pathname.split('/').pop() ?? '')
      const install = s.installs.find((x) => x.id === id)
      if (!install) return { status: 404, body: { error: { code: 'not_found', message: 'Not found' } } }
      // The raw key is in this one answer and nowhere else.
      return ok({ ...install, fingerprint: 'f00d', key: 'h0_0123456789abcdef0123456789abcdef' })
    },
  },
  {
    method: 'GET',
    path: rx('/api/auth/status'),
    reply: (_r, s) => {
      const { requireAuth, signedIn } = fixture(s)
      return ok({ auth_required: requireAuth, has_admin_key: true, lan_exposed: false, admin_gated: requireAuth, admin_sign_in_required: requireAuth && !signedIn, tier: signedIn ? 'admin' : 'anon' })
    },
  },
  {
    method: 'POST',
    path: rx(V2.authLogout),
    reply: (_r, s) => {
      fixture(s).signedIn = false
      return ok({ ok: true })
    },
  },
  {
    method: 'POST',
    path: rx('/api/auth/login'),
    reply: (_r, s) => {
      fixture(s).signedIn = true
      return ok({ ok: true, tier: 'admin', session_ttl_s: 28800 })
    },
  },
  { method: 'GET', path: rx('/api/auth/exposure'), reply: () => ok(exposure) },
  {
    method: 'PUT',
    path: rx('/api/auth/require'),
    reply: (r, s) => {
      const f = fixture(s)
      f.requireAuth = Boolean(asObj(r.body).require_auth)
      f.config = { ...f.config, security: { require_auth: f.requireAuth } }
      return ok({ require_auth: f.requireAuth, tier: 'admin' })
    },
  },
  { method: 'POST', path: rx('/api/backup'), reply: () => ok({ settings: {}, agents: [], profiles: [] }) },
  {
    method: 'POST',
    path: rx('/api/backup/restore'),
    reply: () => ok({ changes: [{ key: 'network.public_url', from: 'http://hal0.local', to: 'https://hal0.example' }, { key: 'telemetry.channel', from: 'stable', to: 'nightly' }] }),
  },
  { method: 'POST', path: rx('/api/settings/reset'), reply: () => ok({}) },
]

/**
 * The long variant. The variant is chosen by the mock state, so the same handlers serve
 * both; this export names the long shape for the specs that ask for it.
 */
export const long: MockHandler[] = handlers
