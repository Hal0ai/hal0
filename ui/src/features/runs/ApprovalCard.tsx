import { useState } from 'react'
import { AgentMark, Banner, Button, Chip, StateMark, relTime, type Tone } from '../../ui'
import type { AgentKind, ApprovalRequest } from '../../api/v2/types'
import { COPY, copyText } from './copy'
import './runs.css'

export interface ApprovalCardProps {
  approval: ApprovalRequest
  agentKind: AgentKind
  onDecide(choice: 'approve' | 'deny'): Promise<void>
}

/** "Denied by you · 2m ago". The by-part and the time are left out when the server gave none. */
function decidedLine(a: ApprovalRequest): string {
  const word = a.state === 'approved' ? COPY.label.approvedResult : COPY.label.deniedResult
  const who = a.decided_by === 'operator' ? COPY.label.byYou : a.decided_by === 'hermes' ? COPY.label.inAgent : ''
  const when = a.decided_at ? ` · ${relTime(a.decided_at, new Date())}` : ''
  return `${word}${who}${when}`
}

/**
 * One question a run asked. Both buttons wait for the server: while the answer is in
 * flight neither can be pressed again, and a failure puts them back and says so.
 */
export function ApprovalCard({ approval, agentKind, onDecide }: ApprovalCardProps) {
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

  if (approval.state !== 'pending') {
    const tone: Tone = approval.state === 'approved' ? 'ok' : 'err'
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
        <AgentMark name={approval.agent} tip={approval.agent} />
        <span className="runs-approval-summary">{approval.summary}</span>
        {agentKind === 'hermes-profile' ? null : <Chip tone="warn" tip={COPY.tip.outsideAgent}>{COPY.label.outsideAgent}</Chip>}
      </div>
      <div className="runs-approval-tool">
        <span className="runs-approval-tool-name">{approval.tool}</span>
      </div>
      {error ? <Banner tone="err" title={copyText('approvalFailed')} tip={error} /> : null}
      <div className="runs-approval-actions">
        <Button variant="primary" size="sm" pending={pending} onClick={() => void decide('approve')}>
          {COPY.action.approve}
        </Button>
        <Button variant="ghost" size="sm" pending={pending} onClick={() => void decide('deny')}>
          {COPY.action.deny}
        </Button>
      </div>
    </div>
  )
}
