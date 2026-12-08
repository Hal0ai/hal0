import type { ComponentProps } from 'react'
// The Slots tab: the memory the box holds and the slots that hold it.
//
// One list, one template: the state mark, the slot, the model, the device, the
// context, the memory, the speed, the agents and the row actions.
import { AgentMarks, bytes, EmptyState, Icon, IconButton, laneOf, ListGrid, Menu, Meter, SlotPill, StateMark, Tip, type Column } from '../../ui'
import { COPY, say } from './copy'
import { ctxLabel, type MemorySlot, deviceKey, slotGroups, stateTone, stateTip, speedLabel, type SlotRow } from './rows'

export type SlotActionKind = 'load' | 'unload' | 'restart' | 'swap' | 'rename' | 'delete' | 'logs'

export interface SlotAction {
  kind: SlotActionKind
  row: SlotRow
}

export interface SlotsTabProps {
  rows: SlotRow[]
  totalBytes: number
  /** Held by other guests of the pool: the `sys` part of the bar. */
  otherBytes?: number
  /** The slot with a request in flight; its actions wait. */
  pending: string | null
  onAction(action: SlotAction): void
  onOpen(row: SlotRow): void
  onCreate(kind: 'model' | 'utility'): void
  /** The memory engine's own slot, when the box has one. */
  memory: MemorySlot | null
  onOpenMemory(): void
}

type ActionIcon = 'play' | 'stop' | 'refresh'

/** The icons of a row, chosen by state. The menu holds every one of them. */
function rowIcons(row: SlotRow): { kind: SlotActionKind; icon: ActionIcon; label: string }[] {
  if (row.state === 'loaded') {
    return [
      { kind: 'unload', icon: 'stop', label: COPY.action.unload },
      { kind: 'restart', icon: 'refresh', label: COPY.action.restart },
    ]
  }
  if (row.state === 'unloaded' && row.model) return [{ kind: 'load', icon: 'play', label: COPY.action.load }]
  return []
}

/** The menu of a row: every icon action of the row, plus the rest. */
function rowMenu(row: SlotRow): { key: SlotActionKind; label: string; icon?: ActionIcon; danger?: boolean }[] {
  const items: { key: SlotActionKind; label: string; icon?: ActionIcon; danger?: boolean }[] = []
  for (const a of rowIcons(row)) items.push({ key: a.kind, label: a.label, icon: a.icon })
  items.push({ key: 'swap', label: COPY.action.swap })
  items.push({ key: 'rename', label: COPY.action.rename })
  items.push({ key: 'logs', label: COPY.action.logs })
  items.push({ key: 'delete', label: COPY.action.delete, danger: true })
  return items
}

const JOB: Record<SlotRow['job'], string> = {
  text: 'Text',
  image: 'Image',
  stt: COPY.label.speechToText,
  tts: COPY.label.textToSpeech,
  embed: COPY.label.embeddings,
  rerank: COPY.label.reranking,
}

/** "6.0 GB" becomes the number plus a small dim unit. */
function withUnit(text: string) {
  const at = text.lastIndexOf(' ')
  if (at < 0) return text
  return <>{text.slice(0, at)} <i className="slots-unit">{text.slice(at + 1)}</i></>
}

function slotColumns(pending: string | null, onAction: (a: SlotAction) => void): Column<SlotRow>[] {
  const icon = (r: SlotRow, a: { kind: SlotActionKind; icon: ActionIcon; label: string }) => (
    <IconButton key={a.kind} icon={a.icon} label={`${a.label} ${r.name}`} pending={pending === r.name} onClick={() => onAction({ kind: a.kind, row: r })} />
  )
  return [
    { key: 'state', header: '', kind: 'mark', cell: (r) => <StateMark tone={stateTone(r.state)} tip={stateTip(r)} />, phone: 'line' },
    { key: 'slot', header: COPY.header.slot, kind: 'pill', cell: (r) => <SlotPill slot={r.name} kind={r.kind} off={r.state !== 'loaded'} />, tip: (r) => r.address, phone: 'line' },
    {
      key: 'model',
      header: COPY.header.model,
      kind: 'text',
      cell: (r) => (
        <>
        <button
          type="button"
          className={`slots-plug${r.state === 'loaded' ? '' : ' slots-plug-off'}${r.model ? '' : ' slots-plug-empty'}${r.state === 'failed' ? ' slots-plug-bad' : ''}`}
          data-lane={laneOf(r.name)}
          data-tip={r.model ? COPY.label.swapModel : COPY.label.pickModel}
          aria-label={`${r.model ?? COPY.label.noModel}. ${r.model ? COPY.label.swapModel : COPY.label.pickModel}`}
          onClick={(e) => {
            e.stopPropagation()
            onAction({ kind: 'swap', row: r })
          }}
        >
          <span className="slots-pin" />
          <span className="slots-mm">
            <b>{r.model ?? COPY.label.noModel}</b>
            <span>{r.state === 'failed' && r.reason ? r.reason : r.state === 'loading' ? COPY.label.loadingIntoMemory : r.model ? JOB[r.job] : COPY.label.pickModel}</span>
            {r.state === 'loading' ? <span className="slots-prog" /> : null}
          </span>
          {r.vision ? (
            <span className="slots-eye" data-tip={COPY.tip.vision}>
              <Icon name="eye" />
            </span>
          ) : null}
          <span className="slots-sw">
            <Icon name={r.model ? 'put' : 'plus'} />
          </span>
        </button>
        <span className="slots-figs">
          <span className="slots-where">{deviceKey(r.backend.split('·').pop()?.trim() ?? r.backend).toUpperCase()}</span>
          <span>{r.model && r.ctx ? ctxLabel(r.ctx) : ''}</span>
          <span>{r.model && r.memBytes !== null ? withUnit(bytes(r.memBytes)) : '–'}</span>
          <span>{r.tokensPerS && r.tokensPerS > 0 ? <>{speedLabel(r.tokensPerS)} <i className="slots-unit">{COPY.label.tokPerS}</i></> : '–'}</span>
        </span>
      </>
      ),
      tip: (r) => r.model ?? COPY.label.noModel,
      phone: 1,
    },
    { key: 'device', header: COPY.label.runsOn, kind: 'text', cell: (r) => <span className="slots-where">{deviceKey(r.backend.split('·').pop()?.trim() ?? r.backend).toUpperCase()}</span>, tip: (r) => r.backend, phone: 'drop' },
    { key: 'ctx', header: COPY.header.ctx, kind: 'num', cell: (r) => (r.model && r.ctx ? ctxLabel(r.ctx) : ''), phone: 'drop' },
    { key: 'memory', header: COPY.label.memoryHead, kind: 'num', cell: (r) => (r.model && r.memBytes !== null ? withUnit(bytes(r.memBytes)) : '–'), phone: 'drop' },
    { key: 'speed', header: COPY.label.speed, kind: 'num', cell: (r) => (r.tokensPerS === null || !(r.tokensPerS > 0) ? '–' : <>{speedLabel(r.tokensPerS)} <i className="slots-unit">{COPY.label.tokPerS}</i></>), phone: 'drop' },
    { key: 'agents', header: COPY.header.agents, kind: 'chips', cell: (r) => (r.callers.length > 0 ? <AgentMarks names={r.callers} /> : null), tip: (r) => (r.callers.length > 0 ? r.callers.join(', ') : `${COPY.label.noCallers}: ${r.address}`), phone: 'line' },
    {
      key: 'actions',
      header: '',
      kind: 'actions',
      cell: (r) => <span className="slots-acts" onClick={(e) => e.stopPropagation()}>{rowIcons(r).map((a) => icon(r, a))}</span>,
      phone: 'drop',
    },
    {
      key: 'more',
      header: '',
      kind: 'actions',
      cell: (r) => (
        <span className="slots-acts" onClick={(e) => e.stopPropagation()}>
          <Menu label={COPY.action.more} items={rowMenu(r).map((it) => ({ ...it, disabled: false, onSelect: () => onAction({ kind: it.key, row: r }) }))} trigger={<IconButton icon="dots" label={`${COPY.action.more} ${r.name}`} pending={pending === r.name} />} />
        </span>
      ),
      phone: 'line',
    },
  ]
}

export function SlotsTab({ rows, totalBytes, otherBytes = 0, pending, onAction, onOpen, onCreate, memory, onOpenMemory }: SlotsTabProps) {
  const used = rows.reduce((n, r) => n + (r.memBytes ?? 0), 0)
  const free = Math.max(0, totalBytes - used - otherBytes)
  return (
    <div className="slots-tab">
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
      {rows.length === 0 ? <EmptyState title={say('noSlots')} /> : null}
      {slotGroups(rows).map((g) => (
        <section key={g.key}>
          <h2 className="slots-grp">
            {g.label}
            <span>{g.key === 'model' ? COPY.tip.modelSlotsNote : COPY.tip.utilitySlotsNote}</span>
          </h2>
          <div className="slots-card">
          <ListGrid<SlotRow>
            id="slots"
            columns={slotColumns(pending, onAction)}
            groups={[{ key: g.key, rows: g.rows }]}
            rowKey={(r) => r.name}
            onRowClick={onOpen}
            empty={<span />}
          />
          <button type="button" className="slots-new" onClick={() => onCreate(g.key)}>
            <Icon name="plus" />
            {g.key === 'utility' ? COPY.label.newUtilitySlot : COPY.label.newSlot}
          </button>
          </div>
        </section>
      ))}
      {memory ? (
        <button type="button" className="slots-memlink" onClick={onOpenMemory}>
          <StateMark tone={memory.state === 'loaded' ? 'ok' : 'idle'} tip={memory.state === 'loaded' ? COPY.state.running : COPY.state.stopped} />
          <Icon name="bank" />
          <span className="slots-memlink-tx">
            <b data-tip={COPY.tip.memoryOwn}>{COPY.tip.memoryRunsOwn}</b>
            <span>{COPY.tip.memoryRunsOwnSub}</span>
          </span>
          <span className="slots-memlink-num">{memory.bytes !== null ? withUnit(bytes(memory.bytes)) : '–'}</span>
          <span className="slots-memlink-go">
            {COPY.label.memoryHead}
            <Icon name="right" />
          </span>
        </button>
      ) : null}
    </div>
  )
}

function MemBar({ rows, total, free, other }: { rows: SlotRow[]; total: number; free: number; other: number }) {
  const held = rows.filter((r) => (r.memBytes ?? 0) > 0)
  const parts: ComponentProps<typeof Meter>['parts'] = held.map((r) => ({ key: r.name, value: r.memBytes ?? 0, tone: 'live', tip: `${r.name}: ${bytes(r.memBytes ?? 0)}`, lane: laneOf(r.name), label: r.name }))
  if (other > 0) parts.unshift({ key: 'sys', value: other, tone: 'idle', tip: `${COPY.label.sys}: ${bytes(other)}`, lane: 'sys', label: COPY.label.sys })
  parts.push({ key: 'free', value: free, tone: 'idle', tip: `${COPY.label.free}: ${bytes(free)}`, lane: 'free', label: '' })
  return <Meter parts={parts} total={Math.max(total, other + held.reduce((n, r) => n + (r.memBytes ?? 0), 0))} />
}
