import { StateMark, type Tone } from './StateMark'
import './Strip.css'

export interface StripProps {
  items: { tone: Tone; label: string; tip: string; href?: string }[]
  empty: string
}

export function Strip({ items, empty }: StripProps) {
  if (items.length === 0) return <div className="u-strip u-strip-empty">{empty}</div>
  return (
    <div className="u-strip">
      {items.map((it, i) => {
        const body = (
          <>
            <StateMark tone={it.tone} tip={it.tip} />
            <span className="u-strip-label">{it.label}</span>
          </>
        )
        return it.href ? (
          <a key={`${i}-${it.label}`} className="u-strip-item" href={it.href}>
            {body}
          </a>
        ) : (
          <span key={`${i}-${it.label}`} className="u-strip-item">
            {body}
          </span>
        )
      })}
    </div>
  )
}
