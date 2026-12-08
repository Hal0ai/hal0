import { useAreaQuery, type SlotLike } from '../api/v2'
import { Icon } from '../ui'
import { LIVE_STATES } from '../areas/chat/Home'
import { AREAS } from './areas'
import { COPY } from './copy'
import type { AreaId } from './route'

export interface RailProps {
  active: AreaId
  onGo: (id: AreaId) => void
}

/** How many of the box's slots hold a model. Nothing shows until the box has answered. */
function SlotCount() {
  const slots = useAreaQuery<SlotLike[]>(['shell', 'slots'], '/api/slots')
  if (slots.status !== 'ok') return null
  // Same list as the Slots page and Activity: no synthetic upstream rows, not the memory slot.
  const real = slots.data.filter((s) => !(s as { _synthetic?: boolean })._synthetic && s.name !== 'memory')
  const loaded = real.filter((s) => LIVE_STATES.includes(s.state)).length
  return (
    <div className="app-rail-foot" data-tip={COPY.text.slotCount}>
      <span className="app-rail-dot" data-on={loaded > 0 ? 'true' : 'false'} />
      <span>{`${loaded}/${real.length} ${COPY.label.slotsShort.toLowerCase()}`}</span>
    </div>
  )
}

export function Rail({ active, onGo }: RailProps) {
  return (
    <nav className="app-rail" aria-label={COPY.label.nav}>
      <div className="app-brand" aria-hidden="true">
        hal<b>0</b>
      </div>
      {AREAS.map((a) => (
        <button
          key={a.id}
          type="button"
          className="app-rail-btn"
          aria-current={a.id === active ? 'page' : undefined}
          data-tip={a.label}
          onClick={() => onGo(a.id)}
        >
          <Icon name={a.icon} />
          <span>{a.short}</span>
        </button>
      ))}
      <SlotCount />
    </nav>
  )
}
