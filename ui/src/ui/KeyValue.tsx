import type { ReactNode } from 'react'
import { copyWithToast } from './CopyButton'
import { IconButton } from './IconButton'
import './KeyValue.css'

export interface KeyValueProps {
  rows: { label: string; value: ReactNode; tip?: string; copy?: string }[]
}

export function KeyValue({ rows }: KeyValueProps) {
  return (
    <dl className="u-kv">
      {rows.map((r) => (
        <div className="u-kv-row" key={r.label}>
          <dt data-tip={r.tip} tabIndex={r.tip ? 0 : undefined}>
            {r.label}
          </dt>
          <dd>
            {r.value}
            {r.copy !== undefined ? (
              <IconButton icon="copy" label={r.label} onClick={() => void copyWithToast(r.copy ?? '')} />
            ) : null}
          </dd>
        </div>
      ))}
    </dl>
  )
}
