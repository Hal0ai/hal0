// The slot drawer: what one slot is, who calls it and what went wrong.
import { toHash } from '../../app/route'
import { AgentMarks, Banner, Button, bytes, Drawer, KeyValue, StateMark } from '../../ui'
import { COPY } from './copy'
import { ctxLabel, stateTone, stateTip, type SlotRow } from './rows'
import type { SlotAction } from './SlotsTab'

export interface SlotDrawerProps {
  row: SlotRow | null
  onClose(): void
  onAction(action: SlotAction): void
}

export function SlotDrawer({ row, onClose, onAction }: SlotDrawerProps) {
  return (
    <Drawer title={row?.name ?? ''} open={row !== null} onClose={onClose}>
      {row ? (
        <div className="slots-drawer">
          <div className="slots-drawer-state">
            <StateMark tone={stateTone(row.state)} tip={stateTip(row)} />
          </div>
          <KeyValue
            rows={[
              { label: COPY.label.address, value: row.address, copy: row.address },
              { label: COPY.label.model, value: row.model ?? COPY.label.noModel },
              { label: COPY.label.profile, value: row.profile ?? '–' },
              { label: COPY.label.backend, value: row.backend },
              { label: COPY.label.memory, value: row.memBytes === null ? '–' : bytes(row.memBytes) },
              { label: COPY.label.context, value: ctxLabel(row.ctx) },
            ]}
          />
          <section className="slots-drawer-callers">
            <h3 className="slots-drawer-head">{COPY.label.callers}</h3>
            <AgentMarks names={row.callers} />
            <p className="slots-drawer-note">{COPY.tip.callerNote}</p>
          </section>
          {row.state === 'failed' && row.reason ? (
            <Banner
              tone="err"
              title={row.reason}
              action={
                <Button variant="ghost" size="sm" onClick={() => onAction({ kind: 'swap', row })}>
                  {COPY.action.swap}
                </Button>
              }
            />
          ) : null}
          <Button
            variant="ghost"
            size="sm"
            icon="file"
            onClick={() => {
              window.location.hash = toHash({ area: 'activity', tab: 'logs', params: { slot: row.name } })
            }}
          >
            {COPY.action.logs}
          </Button>
        </div>
      ) : null}
    </Drawer>
  )
}
