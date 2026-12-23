import { COPY } from './copy'

export type SectionId =
  | 'access'
  | 'network'
  | 'updates'
  | 'storage'
  | 'hardware'
  | 'secrets'
  | 'health'
  | 'backup'
  | 'about'

export interface SectionDef {
  id: SectionId
  label: string
}

/** The nine sections, in order (ADR-0069 section 7). */
export const SECTIONS: readonly SectionDef[] = [
  { id: 'access', label: COPY.label.access },
  { id: 'network', label: COPY.label.network },
  { id: 'updates', label: COPY.label.updates },
  { id: 'storage', label: COPY.label.storage },
  { id: 'hardware', label: COPY.label.hardware },
  { id: 'secrets', label: COPY.label.secrets },
  { id: 'health', label: COPY.label.health },
  { id: 'backup', label: COPY.label.backup },
  { id: 'about', label: COPY.label.about },
]

export const sectionLabel = (id: string): string => SECTIONS.find((s) => s.id === id)?.label ?? id

export interface SettingEntry {
  section: SectionId
  /** The id of the control; the frame focuses it when a search hits it. */
  id: string
  label: string
  /** Extra words the search matches on. */
  words: string
}

/** Every setting the search knows about. */
export const SETTINGS_INDEX: readonly SettingEntry[] = [
  { section: 'access', id: 'signin', label: COPY.label.signIn, words: 'lock password login' },
  { section: 'access', id: 'keys', label: COPY.label.keys, words: 'agents installs revoke rotate' },
  { section: 'access', id: 'reach', label: COPY.label.reach, words: 'open admin client routes' },
  { section: 'network', id: 'public_url', label: COPY.label.publicUrl, words: 'reverse proxy url address' },
  { section: 'network', id: 'origins', label: COPY.label.origins, words: 'browser origins allowlist' },
  { section: 'network', id: 'local_name', label: COPY.label.localName, words: 'mdns discovery hal0.local' },
  { section: 'updates', id: 'version', label: COPY.label.version, words: 'check now update' },
  { section: 'updates', id: 'channel', label: COPY.label.channel, words: 'stable preview nightly build' },
  { section: 'updates', id: 'rollback', label: COPY.label.rollback, words: 'previous version' },
  { section: 'storage', id: 'folder', label: COPY.label.modelFolder, words: 'models path move' },
  { section: 'storage', id: 'space', label: COPY.label.space, words: 'disk free size' },
  { section: 'hardware', id: 'devices', label: COPY.label.devices, words: 'gpu npu cpu memory' },
  { section: 'hardware', id: 'scan', label: COPY.label.scan, words: 'rescan probe' },
  { section: 'secrets', id: 'stored', label: COPY.label.stored, words: 'token provider key value' },
  { section: 'health', id: 'checks', label: COPY.label.checks, words: 'doctor diagnose' },
  { section: 'health', id: 'bundle', label: COPY.label.bundle, words: 'diagnostics support zip download logs' },
  { section: 'backup', id: 'backup', label: COPY.label.backUp, words: 'export file' },
  { section: 'backup', id: 'restore', label: COPY.label.restore, words: 'import file' },
  { section: 'backup', id: 'reset', label: COPY.label.reset, words: 'defaults erase' },
  { section: 'about', id: 'version', label: COPY.label.version, words: 'build' },
  { section: 'about', id: 'licence', label: COPY.label.licence, words: 'license' },
  { section: 'about', id: 'telemetry', label: COPY.label.telemetry, words: 'anonymous usage numbers' },
]

/** The settings a query hits. An empty query hits nothing. */
export function searchSettings(q: string): SettingEntry[] {
  const needle = q.trim().toLowerCase()
  if (!needle) return []
  return SETTINGS_INDEX.filter((e) =>
    `${e.label} ${e.words} ${sectionLabel(e.section)}`.toLowerCase().includes(needle),
  )
}
