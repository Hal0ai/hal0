import { Button, Drawer, Icon, KeyValue, StateMark, Unavailable, relTime } from '../../ui'
import { modelState, useMentalModel, type MentalModel } from '../../api/v2/memory'
import { COPY } from './copy'

export interface ModelDrawerProps {
  model: MentalModel
  bankName: string
  /** When models refresh by themselves, from the refresh policy (null when unknown). */
  refreshes: string | null
  engineOn: boolean
  refreshing: boolean
  onClose: () => void
  onRefresh: () => void
  onEdit: () => void
  onDelete: () => void
}

/** One mental model: the question, the answer agents read, when it was written and what it was written from. */
export function ModelDrawer(props: ModelDrawerProps) {
  const { model, bankName, refreshes, engineOn, refreshing, onClose, onRefresh, onEdit, onDelete } = props
  // The list leaves the answer's sources out; the one-model read carries them.
  const full = useMentalModel(model.bank, model.id)
  const m = full.status === 'ok' ? full.data : model
  const state = modelState(m)
  return (
    <Drawer
      title={m.name}
      open
      onClose={onClose}
      footer={
        <>
          <span data-tip={engineOn ? undefined : COPY.tip.refreshStopped}>
            <Button variant="primary" size="sm" icon="refresh" disabled={!engineOn} pending={refreshing} onClick={onRefresh}>
              {COPY.action.refresh}
            </Button>
          </span>
          <Button variant="ghost" size="sm" icon="edit" onClick={onEdit}>
            {COPY.action.edit}
          </Button>
          <span className="mm-spacer" />
          <Button variant="danger" size="sm" onClick={onDelete}>
            {COPY.action.delete}
          </Button>
        </>
      }
    >
      <div className="mm-drawer-state">
        <StateMark tone={state === 'fresh' ? 'ok' : state === 'stale' ? 'warn' : 'err'} tip={COPY.text.stateTip(state)} />
        <span>{COPY.text.stateTip(state)}</span>
      </div>
      {state === 'failed' ? (
        <div className="mm-wrong-strip" role="status">
          <Icon name="warn" />
          <span>{COPY.text.failedStrip}</span>
        </div>
      ) : state === 'stale' ? (
        <div className="mm-stale-strip" role="status">
          <Icon name="refresh" />
          <span>{COPY.text.staleStrip}</span>
        </div>
      ) : null}
      {full.status === 'unavailable' ? <Unavailable reason={full.reason} retry={full.retry} /> : null}
      <div className="mm-sec">
        <h3 className="mm-sec-title">{COPY.label.question}</h3>
        <p className="mm-drawer-text">{m.question}</p>
      </div>
      <div className="mm-sec">
        <h3 className="mm-sec-title">{COPY.label.answer}</h3>
        <p className="mm-drawer-text">{m.content || COPY.text.notWritten}</p>
      </div>
      <KeyValue
        rows={[
          { label: COPY.label.refreshed, value: m.content && m.refreshed_at ? relTime(m.refreshed_at, new Date()) : COPY.text.notRecorded, tip: m.refreshed_at ?? undefined },
          { label: COPY.label.writtenFrom, value: m.written_from === null ? COPY.text.notRecorded : COPY.text.writtenFromN(m.written_from) },
          { label: COPY.label.bank, value: bankName },
          { label: COPY.label.refreshes, value: COPY.text.refreshesWhen(refreshes) },
        ]}
      />
    </Drawer>
  )
}
