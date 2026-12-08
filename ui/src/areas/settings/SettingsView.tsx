import { useEffect, useState, type ComponentType } from 'react'
import { useRoute, type Route } from '../../app/route'
import { Icon } from '../../ui'
import { ApplyBar } from './ApplyBar'
import { COPY, text } from './copy'
import { SECTIONS, searchSettings, sectionLabel, type SectionId } from './index-entries'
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

  useEffect(() => {
    if (!focusId) return
    const el = document.getElementById(`se-${focusId}`)
    el?.focus()
  }, [focusId, section])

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
      <div className="se-cols">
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
                <b>{s.label}</b>
                <Icon name="right" />
              </button>
            ))}
          </nav>
        )}
      </aside>
        <section className="se-main" aria-label={sectionLabel(section)} data-focus={focusId ? `se-${focusId}` : undefined}>
          <h2 className="se-title">{sectionLabel(section)}</h2>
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
