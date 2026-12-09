import { useAreaQuery, type SlotLike } from '../api/v2'
import { Icon } from '../ui'
import { usePausedSlots } from '../areas/slots/paused'
import { countSlots } from '../areas/slots/rows'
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
  const paused = usePausedSlots()
  if (slots.status !== 'ok') return null
  // Same count as the Slots page and Activity (countSlots): no synthetic upstream rows, not the memory slot.
  const { loaded, total } = countSlots(slots.data, paused)
  return (
    <div className="app-rail-foot" data-tip={COPY.text.slotCount}>
      <span className="app-rail-dot" data-on={loaded > 0 ? 'true' : 'false'} />
      <span>{`${loaded}/${total} ${COPY.label.slotsShort.toLowerCase()}`}</span>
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
