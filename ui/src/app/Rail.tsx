import { Icon } from '../ui'
import { AREAS } from './areas'
import { COPY } from './copy'
import type { AreaId } from './route'

export interface RailProps {
  active: AreaId
  onGo: (id: AreaId) => void
}

export function Rail({ active, onGo }: RailProps) {
  return (
    <nav className="app-rail" aria-label={COPY.label.nav}>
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
    </nav>
  )
}
