import type { ReactNode } from 'react'
import './Card.css'

export interface CardProps {
  title?: string
  tip?: string
  actions?: ReactNode
  children?: ReactNode
}

export function Card({ title, tip, actions, children }: CardProps) {
  return (
    <section className="u-card">
      {title || actions ? (
        <header className="u-card-head">
          {title ? (
            <h3 className="u-card-title" data-tip={tip} tabIndex={tip ? 0 : undefined}>
              {title}
            </h3>
          ) : null}
          {actions ? <div className="u-card-actions">{actions}</div> : null}
        </header>
      ) : null}
      {children}
    </section>
  )
}
