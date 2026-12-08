import type { ReactNode } from 'react'
import { Icon } from './Icon'
import './PageHeader.css'

export interface PageHeaderProps {
  title: string
  /** Hover text for the small info mark after the title. */
  tip?: string
  /** The area's tab group (a Tabs element). */
  tabs?: ReactNode
  /** The area's primary button and any quiet siblings. */
  actions?: ReactNode
}

/** The one header row every area opens with: title and info mark left, tabs and primary action right, a rule under it. */
export function PageHeader({ title, tip, tabs, actions }: PageHeaderProps) {
  return (
    <header className="u-pagehead">
      <h1 className="u-pagehead-title">{title}</h1>
      {tip ? (
        <span className="u-pagehead-tip" data-tip={tip} tabIndex={0}>
          <Icon name="info" />
        </span>
      ) : null}
      <span className="u-pagehead-sp" />
      {tabs}
      {actions}
    </header>
  )
}
