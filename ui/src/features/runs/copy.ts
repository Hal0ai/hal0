import { emptyCopy, type Copy } from '../../ui/copy-type'

/** Every visible word of the runs kit. Short text rules: ui/__tests__/copy-lint.test.ts. */
export const COPY: Copy = {
  ...emptyCopy(),
  label: {
    outsideAgent: 'Outside agent',
    ownModel: 'Own model',
    worktree: 'Worktree',
    readOnly: 'Read only',
    manual: 'Manual',
    smart: 'Smart',
    auto: 'Auto',
  },
  header: {
    agent: 'Agent',
    slot: 'Slot',
    task: 'Task',
    tools: 'Tools',
    time: 'Time',
    path: 'Path',
    added: 'Added',
    removed: 'Removed',
    steps: 'Steps',
    merge: 'Merge',
  },
  tab: {},
  action: {
    expand: 'Show details',
    collapse: 'Hide details',
    openActivity: 'Open in Activity',
    openChat: 'Open in Chat',
    approve: 'Approve',
    deny: 'Deny',
    merge: 'Merge',
    decline: 'Decline',
    undo: 'Undo',
    reviewAgain: 'Review again',
    mergeAgain: 'Merge again',
  },
  tip: {
    headless: 'Runs headless on this box, outside hal0.',
    outsideAgent: 'An outside agent. It brings its own model and its own tools.',
    protectedPath: 'A protected path. A change here always asks.',
    worktree: 'Writes in its own worktree. Its changes stay apart until the merge.',
    readOnly: 'Read only. It reads the project and writes nothing.',
    ownModel: 'It brings its own model, so it needs no slot.',
    undoTag: 'The undo tag of this merge.',
    mode: 'The merge mode of this project.',
  },
  state: {
    queued: 'Queued',
    queuedForSwap: 'Queued for swap',
    running: 'Running',
    waitingApproval: 'Waiting for approval',
    done: 'Done',
    failed: 'Failed',
    cancelled: 'Cancelled',
    approved: 'Approved',
    denied: 'Denied',
    testsGreen: 'Tests green',
    testsRed: 'Tests red',
    testsNone: 'No test result',
    needsOperator: 'Needs the operator',
    merged: 'Merged',
    declined: 'Not merged',
    undone: 'Undone',
    stepRunning: 'Running',
    stepOk: 'Done',
    stepFailed: 'Failed',
  },
  text: {
    approvalFailed: 'The answer did not reach the server.',
    mergeFailed: 'The merge did not reach the server.',
    noFiles: 'No files changed.',
    noRuns: 'No runs yet.',
    mergeInto: 'Merge into',
    undoTip: 'Put the branch back with the undo tag',
    branchKept: 'The branch is kept.',
  },
}

/** A copy text, plain or built. */
export function copyText(key: keyof Copy['text']): string {
  const value = COPY.text[key]
  return typeof value === 'string' ? value : value()
}
