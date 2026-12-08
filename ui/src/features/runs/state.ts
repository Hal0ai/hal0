// State is a mark; the word lives in the mark's tip. The maps live here, not in a
// component, so every state word reaches a tip and never a visible label.
import type { MergeView, RunState, Step } from '../../api/v2/types'
import type { Tone } from '../../ui'
import { COPY } from './copy'

const RUN_TONE: Record<RunState, Tone> = {
  queued: 'idle',
  'queued-for-swap': 'warn',
  running: 'live',
  'waiting-approval': 'live',
  done: 'ok',
  failed: 'err',
  cancelled: 'idle',
}

const RUN_WORD: Record<RunState, string> = {
  queued: COPY.state.queued,
  'queued-for-swap': COPY.state.queuedForSwap,
  running: COPY.state.running,
  'waiting-approval': COPY.state.waitingApproval,
  done: COPY.state.done,
  failed: COPY.state.failed,
  cancelled: COPY.state.cancelled,
}

const STEP_TONE: Record<Step['state'], Tone> = {
  running: 'live',
  ok: 'ok',
  failed: 'err',
}

const STEP_WORD: Record<Step['state'], string> = {
  running: COPY.state.stepRunning,
  ok: COPY.state.stepOk,
  failed: COPY.state.stepFailed,
}

/** The mark tone of a run state. */
export const stateTone = (state: RunState): Tone => RUN_TONE[state]

/** The tip of a run state. A queued-for-swap run carries the reason it waits. */
export const stateTip = (state: RunState, reason?: string): string =>
  reason ? `${RUN_WORD[state]}: ${reason}` : RUN_WORD[state]

/** The mark tone of a tool step. */
export const stepTone = (state: Step['state']): Tone => STEP_TONE[state]

/** The tip of a tool step. */
export const stepTip = (state: Step['state']): string => STEP_WORD[state]

/** The mark tone of a test result. */
export const testsTone = (tests: 'green' | 'red' | 'none'): Tone =>
  tests === 'green' ? 'ok' : tests === 'red' ? 'err' : 'idle'

/** The tip of a test result. */
export const testsTip = (tests: 'green' | 'red' | 'none'): string =>
  tests === 'green' ? COPY.state.testsGreen : tests === 'red' ? COPY.state.testsRed : COPY.state.testsNone

/** The mark tone of a merge. */
export const mergeTone = (merge: MergeView): Tone => {
  if (merge.state === 'merged') return 'ok'
  if (merge.state === 'needs-operator') return 'warn'
  if (merge.state === 'denied') return 'err'
  return 'idle'
}

/** The tip of a merge. */
export const mergeTip = (merge: MergeView): string => {
  if (merge.state === 'merged') return COPY.state.merged
  if (merge.state === 'needs-operator') return COPY.state.needsOperator
  if (merge.state === 'denied') return COPY.state.denied
  if (merge.state === 'declined') return COPY.state.declined
  return COPY.state.undone
}
