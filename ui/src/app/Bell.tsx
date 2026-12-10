import { useEffect, useRef, useState } from 'react'
import { agentOfClient, clearFailedCall } from '../api/hooks/approvalOutcomes'
import { useApproveApproval, useDenyApproval } from '../api/hooks/useAgents'
import { useSlotRestart } from '../api/hooks/useSlots'
import { useClearPullJob, useRetryPull } from '../api/hooks/useModels'
import { Button, Icon, StateMark } from '../ui'
import { COPY } from './copy'
import { firstTextArg, useNotices, waitingText, type Notice } from './notifications'
import { toHash, type Route } from './route'

function line(n: Notice): string {
  switch (n.kind) {
    case 'approval':
      return (COPY.text.approvalAsk as (a: string, t: string, g: string, w: string) => string)(
        agentOfClient(n.approval.client_id),
        n.approval.tool,
        firstTextArg(n.approval.args),
        waitingText(n.approval.enqueued_at),
      )
    case 'failed-call':
      return (COPY.text.callFailed as (a: string, t: string, e: string) => string)(n.call.agent, n.call.tool, n.call.error)
    case 'slot':
      return (COPY.text.slotFailed as (t: string) => string)(n.name)
    case 'pull':
      return (COPY.text.pullFailed as (t: string) => string)(n.name)
    case 'update':
      return (COPY.text.updateReady as (t: string) => string)(n.version)
    case 'drift':
      return (COPY.text.driftSome as (t: number) => string)(n.count)
  }
}

function Row({ n }: { n: Notice }) {
  const approve = useApproveApproval()
  const deny = useDenyApproval()
  const clear = useClearPullJob()
  const retry = useRetryPull()
  const restart = useSlotRestart()
  const go = (r: Route) => { window.location.hash = toHash(r) }
  const failed = approve.isError || deny.isError
  return (
    <li className="app-bell-row" data-kind={n.kind}>
      <span className="app-bell-text">{line(n)}</span>
      {failed ? <span role="alert">{String(COPY.text.approvalFailed)}</span> : null}
      {restart.isError ? <span role="alert">{String(COPY.text.restartFailed)}</span> : null}
      {retry.isError ? <span role="alert">{String(COPY.text.retryFailed)}</span> : null}
      <span className="app-bell-acts">
        {n.kind === 'approval' ? (
          <>
            <Button variant="ghost" size="sm" onClick={() => go(n.go)}>
              {COPY.action.review}
            </Button>
            <Button variant="primary" size="sm" pending={approve.isPending} disabled={deny.isPending} onClick={() => approve.mutate(n.approval)}>
              {COPY.action.approve}
            </Button>
            <Button variant="ghost" size="sm" pending={deny.isPending} disabled={approve.isPending} onClick={() => deny.mutate(n.approval.id)}>
              {COPY.action.deny}
            </Button>
          </>
        ) : null}
        {n.kind === 'failed-call' ? (
          <Button variant="ghost" size="sm" onClick={() => clearFailedCall(n.call.id)}>
            {COPY.action.clear}
          </Button>
        ) : null}
        {n.kind === 'pull' ? (
          <>
            <Button variant="primary" size="sm" pending={retry.isPending} disabled={clear.isPending} onClick={() => retry.mutate(n.modelId)}>
              {COPY.action.retry}
            </Button>
            <Button variant="ghost" size="sm" pending={clear.isPending} disabled={retry.isPending} onClick={() => clear.mutate(n.modelId)}>
              {COPY.action.clear}
            </Button>
          </>
        ) : null}
        {n.kind === 'slot' ? (
          <>
            <Button variant="primary" size="sm" pending={restart.isPending} onClick={() => restart.mutate(n.name)}>
              {COPY.action.restart}
            </Button>
            <Button variant="ghost" size="sm" onClick={() => go(n.go)}>
              {COPY.action.viewSlot}
            </Button>
          </>
        ) : null}
        {n.kind === 'update' || n.kind === 'drift' ? (
          <Button variant="ghost" size="sm" onClick={() => { window.location.hash = toHash(n.go) }}>
            {COPY.action.open}
          </Button>
        ) : null}
      </span>
    </li>
  )
}

/** The bell in the top bar: what waits for the operator, and the answers that can be given from here. */
export function Bell() {
  const { items, checking, unavailable } = useNotices()
  const [open, setOpen] = useState(false)
  const wrap = useRef<HTMLSpanElement>(null)
  useEffect(() => {
    if (!open) return
    const onKey = (e: KeyboardEvent) => e.key === 'Escape' && setOpen(false)
    const onDown = (e: MouseEvent) => {
      if (wrap.current && !wrap.current.contains(e.target as Node)) setOpen(false)
    }
    document.addEventListener('keydown', onKey)
    document.addEventListener('mousedown', onDown)
    return () => {
      document.removeEventListener('keydown', onKey)
      document.removeEventListener('mousedown', onDown)
    }
  }, [open])
  const count = items.length
  const label = count > 0 ? `${COPY.label.bell}, ${count}` : COPY.label.bell
  return (
    <span className="app-bell" ref={wrap}>
      <button type="button" className="app-bell-btn" aria-label={label} aria-haspopup="true" aria-expanded={open} data-tip={COPY.label.bell} onClick={() => setOpen((o) => !o)}>
        <Icon name="bell" />
        {count > 0 ? <span className="app-bell-count" data-testid="bell-count">{count}</span> : null}
      </button>
      {open ? (
        <div className="app-bell-panel" role="dialog" aria-label={COPY.label.bell}>
          {count > 0 ? (
            <ul className="app-bell-list">
              {items.map((n) => (
                <Row key={n.key} n={n} />
              ))}
            </ul>
          ) : (
            <p className="app-bell-empty">
              {unavailable ? <StateMark tone="warn" tip={String(COPY.text.bellUnavailable)} /> : null}
              {String(unavailable ? COPY.text.bellUnavailable : checking ? COPY.label.bellChecking : COPY.text.bellEmpty)}
            </p>
          )}
        </div>
      ) : null}
    </span>
  )
}
