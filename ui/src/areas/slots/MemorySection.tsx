// The memory the box holds, drawn once above the Slots and Models tabs.
import type { ComponentProps } from 'react'
import { bytes, Icon, laneOf, Meter, Tip } from '../../ui'
import { COPY } from './copy'
import type { SlotRow } from './rows'

export function MemorySection({ rows, totalBytes, otherBytes }: { rows: SlotRow[]; totalBytes: number; otherBytes: number }) {
  const used = rows.reduce((n, r) => n + (r.memBytes ?? 0), 0)
  const free = Math.max(0, totalBytes - used - otherBytes)
  return (
    <section className="slots-mem" aria-label={COPY.label.memoryHead}>
      <div className="slots-mem-h">
        <b>{COPY.label.memoryHead}</b>
        <Tip text={COPY.tip.memoryPool}>
          <span className="slots-info">
            <Icon name="info" />
          </span>
        </Tip>
        <span className="slots-free">
          {bytes(free)} <i>{COPY.label.freeOf} {bytes(totalBytes)}</i>
        </span>
      </div>
      <MemBar rows={rows} total={totalBytes} free={free} other={otherBytes} />
    </section>
  )
}

function MemBar({ rows, total, free, other }: { rows: SlotRow[]; total: number; free: number; other: number }) {
  const held = rows.filter((r) => (r.memBytes ?? 0) > 0)
  const parts: ComponentProps<typeof Meter>['parts'] = held.map((r) => ({ key: r.name, value: r.memBytes ?? 0, tone: 'live', tip: `${r.name}: ${bytes(r.memBytes ?? 0)}`, lane: laneOf(r.name), label: r.name }))
  if (other > 0) parts.unshift({ key: 'sys', value: other, tone: 'idle', tip: `${COPY.label.sys}: ${bytes(other)}`, lane: 'sys', label: COPY.label.sys })
  parts.push({ key: 'free', value: free, tone: 'idle', tip: `${COPY.label.free}: ${bytes(free)}`, lane: 'free', label: '' })
  return <Meter parts={parts} total={Math.max(total, other + held.reduce((n, r) => n + (r.memBytes ?? 0), 0))} />
}
