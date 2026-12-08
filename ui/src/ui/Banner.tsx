import type { ReactNode } from 'react'
import './Banner.css'

export interface BannerProps {
  tone: 'info' | 'ok' | 'warn' | 'err'
  title: string
  tip?: string
  action?: ReactNode
}

export function Banner({ tone, title, tip, action }: BannerProps) {
  return (
    <div className={`u-banner u-banner-${tone}`} role={tone === 'err' ? 'alert' : 'status'}>
      <span className="u-banner-title" data-tip={tip} tabIndex={tip ? 0 : undefined}>
        {title}
      </span>
      {action ? <span className="u-banner-action">{action}</span> : null}
    </div>
  )
}
