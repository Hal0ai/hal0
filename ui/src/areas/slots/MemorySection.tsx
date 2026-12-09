// The memory the box holds, drawn once above the Slots and Models tabs.
import type { ComponentProps } from 'react'
import { bytes, Icon, laneOf, Meter, Tip } from '../../ui'
import { POOL_LABEL, POOL_TIP, type BoxMemory } from '../../api/v2/boxMemory'
import { COPY } from './copy'
import type { SlotRow } from './rows'

export function MemorySection({ rows, totalBytes, otherBytes, pool = 'gpu' }: { rows: SlotRow[]; totalBytes: number; otherBytes: number; pool?: BoxMemory['pool'] }) {
  const used = rows.reduce((n, r) => n + (r.memBytes ?? 0), 0)
  const free = Math.max(0, totalBytes - used - otherBytes)
  return (
    <section className="slots-mem" aria-label={POOL_LABEL[pool]}>
      <div className="slots-mem-h">
        <b>{POOL_LABEL[pool]}</b>
        <Tip text={POOL_TIP[pool]}>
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

const GIB = 1024 ** 3
const FREE_LABEL = 12 * GIB
const gb = (n: number) => (n / GIB).toFixed(1)

/** A segment writes its label only when it is wide enough; the legend under the bar always names every part. */
const LABEL_SHARE = 0.1

function MemBar({ rows, total, free, other }: { rows: SlotRow[]; total: number; free: number; other: number }) {
  const held = rows.filter((r) => (r.memBytes ?? 0) > 0)
  const whole = Math.max(total, other + held.reduce((n, r) => n + (r.memBytes ?? 0), 0))
  const wide = (n: number) => n / whole >= LABEL_SHARE
  const parts: ComponentProps<typeof Meter>['parts'] = held.map((r) => ({
    key: r.name,
    value: r.memBytes ?? 0,
    tone: 'live',
    tip: `${r.name}: ${bytes(r.memBytes ?? 0)}`,
    lane: laneOf(r.name),
    label: wide(r.memBytes ?? 0) ? `${r.name} ${gb(r.memBytes ?? 0)}` : '',
  }))
  if (other > 0) parts.unshift({ key: 'sys', value: other, tone: 'idle', tip: `${COPY.label.sys}: ${bytes(other)}`, lane: 'sys', label: wide(other) ? COPY.label.sysShort : '' })
  parts.push({ key: 'free', value: free, tone: 'idle', tip: `${COPY.label.free}: ${bytes(free)}`, lane: 'free', label: wide(free) ? `${gb(free)} ${COPY.label.free.toLowerCase()}` : '' })
  return (
    <>
      <Meter framed parts={parts} total={whole} />
      <div className="slots-legend">
        {other > 0 ? (
          <span data-lane="sys">
            <i />
            {COPY.label.sysShort} {gb(other)}
          </span>
        ) : null}
        {held.map((r) => (
          <span key={r.name} data-lane={laneOf(r.name)}>
            <i />
            {r.name} {gb(r.memBytes ?? 0)}
          </span>
        ))}
        <span>
          <i />
          {COPY.label.free.toLowerCase()} {gb(free)}
        </span>
      </div>
    </>
  )
}
