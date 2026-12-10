import { useState } from 'react'
import { AgentMark, Banner, Button, Chip, Icon, StateMark, relTime, type Tone } from '../../ui'
import type { AgentKind, ApprovalRequest } from '../../api/v2/types'
import { ApprovalArgs, RunsAs } from './ApprovalArgs'
import { AgentTile } from './ChatBits'
import { COPY, copyText } from './copy'
import './runs.css'

export interface ApprovalCardProps {
  approval: ApprovalRequest
  agentKind: AgentKind
  onDecide(choice: 'approve' | 'deny'): Promise<void>
  /** `chat` draws the card the way the thread does: who asks, the question, the action, then the buttons. */
  variant?: 'table' | 'chat'
}

/** Text with `code` between backticks. */
export function inlineCode(text: string) {
  return text.split('`').map((part, i) => (i % 2 === 1 ? <code key={i}>{part}</code> : part))
}

/** "Denied by you · 2m ago". The by-part and the time are left out when the server gave none. */
function decidedLine(a: ApprovalRequest): string {
  const failed = a.state === 'approved' && a.outcome === 'failed'
  const auto = a.decided_by === 'auto'
  const word = failed ? COPY.text.failedResult : auto && a.state === 'approved' ? COPY.label.autoApprovedResult : a.state === 'approved' ? COPY.label.approvedResult : COPY.label.deniedResult
  const who = a.decided_by === 'operator' ? COPY.label.byYou : a.decided_by === 'hermes' ? COPY.label.inAgent : ''
  const when = a.decided_at ? ` · ${relTime(a.decided_at, new Date())}` : ''
  return `${word}${who}${when}${failed && a.error ? `: ${a.error}` : ''}`
}

const failedCall = (a: ApprovalRequest) => a.state === 'approved' && a.outcome === 'failed'

/** Above a queue of approvals: how many wait, and that the calls block. */
export function ApprovalsWaiting({ count }: { count: number }) {
  if (count < 1) return null
  const tpl = String(count === 1 ? COPY.text.waitingOne : COPY.text.waitingMany)
  return <Banner tone="warn" title={tpl.replace('{count}', String(count))} />
}

/** Shown where a queue has nothing in it. */
export function ApprovalsEmpty() {
  return <p className="runs-approvals-empty" data-testid="approvals-empty">{String(COPY.label.noPending)}</p>
}

/**
 * One question a run asked. Both buttons wait for the server: while the answer is in
 * flight neither can be pressed again, and a failure puts them back and says so.
 */
export function ApprovalCard({ approval, agentKind, onDecide, variant = 'table' }: ApprovalCardProps) {
  const [pending, setPending] = useState(false)
  const [error, setError] = useState<string | null>(null)

  const decide = async (choice: 'approve' | 'deny') => {
    if (pending) return
    setPending(true)
    setError(null)
    try {
      await onDecide(choice)
    } catch (e) {
      setError(e instanceof Error && e.message ? e.message : copyText('approvalFailed'))
    } finally {
      setPending(false)
    }
  }

  if (variant === 'chat') {
    const done = approval.state !== 'pending'
    const word = approval.state === 'approved' ? COPY.label.approvedResult : approval.state === 'denied' ? COPY.label.deniedResult : COPY.label.approveQ
    const ext = agentKind !== 'hermes-profile'
    return (
      <div
        className={`rt-ap${done ? ' rt-ap-done' : ''}${approval.state === 'denied' ? ' rt-ap-denied' : ''}`}
        data-approval={approval.id}
        role="group"
        aria-label={`${COPY.label.approveQ} ${approval.agent}`}
      >
        <div className="rt-aph">
          <AgentTile name={approval.agent} outside={ext} />
          <span className="rt-dim rt-mono">{relTime(approval.created_at, new Date())}</span>
          <b>{`${approval.agent} ${COPY.label.asks}`}</b>
          <code className="rt-dim">{approval.run_id}</code>
          {ext ? (
            <>
              <Chip tip={COPY.tip.outsideAgent}>{COPY.label.outsideAgent.toLowerCase()}</Chip>
              <span className="rt-headless" data-tip={COPY.tip.headless}>
                <Icon name="tool" />
              </span>
              <span className="rt-later" data-tip={COPY.tip.later}>
                {COPY.label.later}
              </span>
            </>
          ) : null}
        </div>
        <div className="rt-ah">
          <Icon name="hand" />
          <span>
            <b>{word}</b> <span className="rt-dim rt-mono">{approval.tool}</span>
          </span>
        </div>
        <div className="rt-ad">{inlineCode(approval.summary)}</div>
        {done ? null : (
          <>
            <RunsAs approval={approval} />
            <ApprovalArgs args={approval.args} targetArgs={approval.target_args} />
          </>
        )}
        {error ? <Banner tone="err" title={copyText('approvalFailed')} tip={error} /> : null}
        {done ? (
          <div className={`rt-res${approval.state === 'denied' || failedCall(approval) ? ' rt-res-err' : ' rt-dim'}`}>{decidedLine(approval)}</div>
        ) : (
          <div className="rt-acts">
            <Button variant="danger" size="sm" pending={pending} onClick={() => void decide('deny')}>
              {COPY.action.deny}
            </Button>
            <Button variant="primary" size="sm" pending={pending} onClick={() => void decide('approve')}>
              {COPY.action.approve}
            </Button>
          </div>
        )}
      </div>
    )
  }

  if (approval.state !== 'pending') {
    const tone: Tone = approval.state === 'approved' && !failedCall(approval) ? 'ok' : 'err'
    return (
      <div className="runs-approval runs-approval-settled" data-approval={approval.id}>
        <StateMark tone={tone} tip={approval.state === 'approved' ? COPY.state.approved : COPY.state.denied} />
        <span className="runs-approval-tool">{approval.tool}</span>
        <span className="runs-approval-result">{decidedLine(approval)}</span>
      </div>
    )
  }

  return (
    <div className="runs-approval" data-approval={approval.id} role="group">
      <div className="runs-approval-head">
        <span className="runs-approval-ts">{relTime(approval.created_at, new Date())}</span>
        <AgentMark name={approval.agent} tip={approval.agent} />
        <span className="runs-approval-requests">{COPY.label.requests}</span>
        <span className="runs-approval-summary">{approval.summary}</span>
        {agentKind === 'hermes-profile' ? null : <Chip tone="warn" tip={COPY.tip.outsideAgent}>{COPY.label.outsideAgent}</Chip>}
      </div>
      <div className="runs-approval-tool">
        <span className="runs-approval-tool-name">{approval.tool}</span>
        <RunsAs approval={approval} />
      </div>
      <ApprovalArgs args={approval.args} targetArgs={approval.target_args} />
      {error ? <Banner tone="err" title={copyText('approvalFailed')} tip={error} /> : null}
      <div className="runs-approval-actions">
        <Button variant="danger" size="sm" pending={pending} onClick={() => void decide('deny')}>
          {COPY.action.deny}
        </Button>
        <Button variant="primary" size="sm" pending={pending} onClick={() => void decide('approve')}>
          {COPY.action.approve}
        </Button>
      </div>
    </div>
  )
}
