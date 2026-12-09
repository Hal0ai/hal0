import { useEffect, useState, type ComponentType } from 'react'
import { useRoute, type Route } from '../../app/route'
import { useAuthStatus } from '../../api/hooks/useAuthStatus'
import { useSecrets } from '../../api/hooks/useSecrets'
import { useServicesHealth } from '../../api/hooks/useServicesHealth'
import { useUpdateState } from '../../api/hooks/useUpdates'
import { Icon, IconButton, PageHeader } from '../../ui'
import { toneOf } from './sections/Health'
import { ApplyBar } from './ApplyBar'
import { COPY, text } from './copy'
import { SECTIONS, searchSettings, sectionLabel, type SectionId } from './index-entries'
import { fill } from './pending'
import { usePending, usePendingStore } from './pending'
import { Access } from './sections/Access'
import { Hardware } from './sections/Hardware'
import { About } from './sections/About'
import { BackupReset } from './sections/BackupReset'
import { Health } from './sections/Health'
import { Network } from './sections/Network'
import { Secrets } from './sections/Secrets'
import { Storage } from './sections/Storage'
import { Updates } from './sections/Updates'

const SUB = COPY.sub ?? {}

const NAV: Record<SectionId, { icon: 'lock' | 'link' | 'update' | 'bank' | 'tool' | 'key' | 'bolt' | 'save' | 'info'; sub: string }> = {
  access: { icon: 'lock', sub: 'access' },
  network: { icon: 'link', sub: 'network' },
  updates: { icon: 'update', sub: 'updates' },
  storage: { icon: 'bank', sub: 'storage' },
  hardware: { icon: 'tool', sub: 'hardware' },
  secrets: { icon: 'key', sub: 'secrets' },
  health: { icon: 'bolt', sub: 'health' },
  backup: { icon: 'save', sub: 'backup' },
  about: { icon: 'info', sub: 'about' },
}

/** Settings that live on another area's own page. */
const ELSEWHERE = [
  { area: 'slots', title: 'elsewhereSlots', sub: 'elsewhereSlots' },
  { area: 'memory', title: 'elsewhereMemory', sub: 'elsewhereMemory' },
  { area: 'agents', title: 'elsewhereAgents', sub: 'elsewhereAgents' },
  { area: 'activity', title: 'elsewhereActivity', sub: 'elsewhereActivity' },
] as const

/** The body of each section. A task adds its section here as it lands. */
const BODIES: Partial<Record<SectionId, ComponentType>> = {
  access: Access,
  network: Network,
  updates: Updates,
  storage: Storage,
  hardware: Hardware,
  secrets: Secrets,
  health: Health,
  backup: BackupReset,
  about: About,
}

export interface SettingsViewProps {
  route: Route
}

/** The settings frame: the sections, the search, and the bar that holds the changes. */
export function SettingsView({ route }: SettingsViewProps) {
  const [, go] = useRoute()
  const [query, setQuery] = useState('')
  const [focusId, setFocusId] = useState<string | null>(null)
  const pending = usePending()
  const section = (SECTIONS.find((s) => s.id === route.tab)?.id ?? 'access') as SectionId
  const hits = searchSettings(query)
  const Body = BODIES[section]
  const auth = useAuthStatus()
  const updates = useUpdateState()
  const secrets = useSecrets()
  const health = useServicesHealth()
  const services = health.services
  const failed = services.filter((x) => toneOf(x) === 'err').length
  const live = (id: SectionId): string => {
    if (id === 'access') return auth.data?.auth_required === false ? text('subAccessOff') : text('subAccessOn')
    if (id === 'updates' && updates.data?.hal0?.current) return fill(text('subVersion'), { v: updates.data.hal0.current })
    if (id === 'secrets' && secrets.data) return fill(text('subSecrets'), { n: secrets.data.length })
    if (id === 'health' && services.length > 0) return failed ? fill(text('subHealthFail'), { n: failed }) : text('subHealthOk')
    return SUB[NAV[id].sub]
  }

  const target = route.id ?? focusId
  useEffect(() => {
    if (target) document.getElementById(`se-${target}`)?.focus()
  }, [target, section])

  const open = (id: SectionId) => {
    setQuery('')
    go({ area: 'settings', tab: id, params: {} })
  }

  const jump = (id: SectionId, control: string) => {
    setFocusId(control)
    open(id)
  }

  const onApply = async () => {
    for (const change of pending.filter((p) => p.applyClass !== 'now')) {
      await change.apply(change.value)
      usePendingStore.getState().remove(change.key)
    }
  }

  return (
    <div className="se-frame">
      <PageHeader title={COPY.label.pageTitle} tip={text('pageTip')} />
      <div className="se-cols" data-open={Boolean(route.tab)}>
        <aside className="se-nav" aria-label={COPY.label.sections}>
        <div className="se-search">
          <Icon name="search" />
          <input
            type="search"
            aria-label={COPY.label.search}
            placeholder={COPY.label.search}
            value={query}
            onChange={(e) => setQuery(e.target.value)}
          />
        </div>
        {query.trim() ? (
          <div className="se-hits" role="listbox" aria-label={COPY.label.search}>
            {hits.length === 0 ? <p className="se-empty">{text('noMatch')}</p> : null}
            {hits.map((h) => (
              <button
                key={`${h.section}-${h.id}`}
                type="button"
                role="option"
                aria-selected="false"
                className="se-hit"
                onClick={() => jump(h.section, h.id)}
              >
                <b>{h.label}</b>
                <span>{sectionLabel(h.section)}</span>
              </button>
            ))}
          </div>
        ) : (
          <nav className="se-list" aria-label={COPY.label.sections}>
            {SECTIONS.map((s) => (
              <button
                key={s.id}
                type="button"
                className="se-sec"
                aria-current={s.id === section}
                onClick={() => open(s.id)}
              >
                <Icon name={NAV[s.id].icon} />
                <span className="se-sec-x">
                  <b>
                    {s.label}
                    {s.id === 'health' && failed > 0 ? <i className="se-dot err" role="img" aria-label={text('aCheckFailed')} data-tip={text('aCheckFailed')} /> : null}
                    {s.id === 'updates' && updates.data?.hal0?.available ? <i className="se-dot" role="img" aria-label={text('updateAvailable')} data-tip={text('updateAvailable')} /> : null}
                  </b>
                  <span>{live(s.id)}</span>
                </span>
                <span className="se-chev"><Icon name="right" /></span>
              </button>
            ))}
          </nav>
        )}
        {query.trim() ? null : (
          <div className="se-else">
            <h3>{COPY.label.elsewhere}</h3>
            {ELSEWHERE.map((e) => (
              <button
                key={e.area}
                type="button"
                className="se-sec"
                onClick={() => go({ area: e.area, tab: undefined, params: {} } as Route)}
              >
                <span className="se-sec-x">
                  <b>{COPY.label[e.title]}</b>
                  <span>{SUB[e.sub]}</span>
                </span>
                <Icon name="right" />
              </button>
            ))}
          </div>
        )}
      </aside>
        <section className="se-main" aria-label={sectionLabel(section)} data-focus={focusId ? `se-${focusId}` : undefined}>
          <div className="se-mh">
            <span className="se-back">
              <IconButton icon="left" label={COPY.label.back} onClick={() => go({ area: 'settings', tab: undefined, params: {} } as Route)} />
            </span>
            <h2 className="se-title">{sectionLabel(section)}</h2>
          </div>
          <div className="se-lg" aria-label={text('legendLabel')}>
            <span><Icon name="bolt" />{text('legendNow')}</span>
            <span><Icon name="refresh" />{text('legendService')}</span>
            <span className="hal0"><Icon name="refresh" />{text('legendHal0')}</span>
          </div>
          {Body ? <Body /> : null}
        </section>
      </div>
      <ApplyBar
        pending={pending}
        onApply={onApply}
        onDiscard={() => {
          usePendingStore.getState().clear()
        }}
      />
    </div>
  )
}
