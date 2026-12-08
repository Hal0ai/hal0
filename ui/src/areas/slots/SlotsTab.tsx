// The Slots tab: the memory the box holds and the slots that hold it.
//
// One list, one template: the state mark, the slot, the model, the device, the
// context, the memory, the speed, the agents and the row actions.
import { AgentMarks, bytes, EmptyState, Icon, IconButton, ListGrid, Menu, Meter, SlotPill, StateMark, type Column } from '../../ui'
import { COPY, say } from './copy'
import { ctxLabel, memoryParts, slotGroups, stateTone, stateTip, speedLabel, type SlotRow } from './rows'

export type SlotActionKind = 'load' | 'unload' | 'restart' | 'swap' | 'rename' | 'delete' | 'logs'

export interface SlotAction {
  kind: SlotActionKind
  row: SlotRow
}

export interface SlotsTabProps {
  rows: SlotRow[]
  totalBytes: number
  /** The slot with a request in flight; its actions wait. */
  pending: string | null
  onAction(action: SlotAction): void
  onOpen(row: SlotRow): void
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

function RowActions({ row, pending, onAction }: { row: SlotRow; pending: boolean; onAction(action: SlotAction): void }) {
  const icons = rowIcons(row)
  const menu = rowMenu(row).map((it) => ({ ...it, onSelect: () => onAction({ kind: it.key, row }) }))
  return (
    <span className="slots-acts" onClick={(e) => e.stopPropagation()}>
      {icons[0] ? (
        <IconButton icon={icons[0].icon} label={icons[0].label} pending={pending} onClick={() => onAction({ kind: icons[0].kind, row })} />
      ) : (
        <span className="slots-sp" aria-hidden="true" />
      )}
      {icons[1] ? (
        <IconButton icon={icons[1].icon} label={icons[1].label} pending={pending} onClick={() => onAction({ kind: icons[1].kind, row })} />
      ) : (
        <span className="slots-sp" aria-hidden="true" />
      )}
      <Menu label={COPY.action.more} items={menu} trigger={<IconButton icon="dots" label={COPY.action.more} pending={pending} />} />
    </span>
  )
}

function slotColumns(pending: string | null, onAction: (action: SlotAction) => void): Column<SlotRow>[] {
  return [
    { key: 'state', header: '', kind: 'mark', cell: (r) => <StateMark tone={stateTone(r.state)} tip={stateTip(r)} />, phone: 'line' },
    { key: 'slot', header: COPY.header.slot, kind: 'pill', cell: (r) => <SlotPill slot={r.name} kind={r.kind} />, tip: (r) => r.address, phone: 'line' },
    {
      key: 'model',
      header: COPY.header.model,
      kind: 'text',
      cell: (r) =>
        r.model ? (
          <span className="slots-model">
            <span className="slots-model-name">{r.model}</span>
            {r.vision ? (
              <span className="slots-eye" data-tip={COPY.tip.vision}>
                <Icon name="eye" />
              </span>
            ) : null}
          </span>
        ) : (
          <span className="slots-muted">{COPY.label.noModel}</span>
        ),
      tip: (r) => r.model ?? COPY.label.noModel,
      phone: 'line',
    },
    { key: 'device', header: COPY.header.device, kind: 'text', cell: (r) => r.backend, tip: (r) => r.backend, phone: 1 },
    { key: 'ctx', header: COPY.header.ctx, kind: 'num', cell: (r) => ctxLabel(r.ctx), tip: (r) => ctxLabel(r.ctx), phone: 2 },
    { key: 'memory', header: COPY.header.memory, kind: 'num', cell: (r) => (r.memBytes === null ? '–' : bytes(r.memBytes)), tip: (r) => (r.memBytes === null ? '–' : bytes(r.memBytes)), phone: 3 },
    { key: 'speed', header: COPY.header.speed, kind: 'num', cell: (r) => speedLabel(r.tokensPerS), tip: (r) => speedLabel(r.tokensPerS), phone: 4 },
    { key: 'agents', header: COPY.header.agents, kind: 'chips', cell: (r) => <AgentMarks names={r.callers} />, phone: 5 },
    {
      key: 'actions',
      header: '',
      kind: 'actions',
      cell: (r) => <RowActions row={r} pending={pending === r.name} onAction={onAction} />,
      phone: 6,
    },
  ]
}

export function SlotsTab({ rows, totalBytes, pending, onAction, onOpen }: SlotsTabProps) {
  return (
    <div className="slots-tab">
      <div className="slots-meter">
        <Meter parts={memoryParts(rows, totalBytes)} total={totalBytes} />
      </div>
      <ListGrid<SlotRow>
        id="slots"
        columns={slotColumns(pending, onAction)}
        groups={slotGroups(rows)}
        rowKey={(r) => r.name}
        onRowClick={onOpen}
        empty={<EmptyState title={say('noSlots')} />}
      />
    </div>
  )
}
