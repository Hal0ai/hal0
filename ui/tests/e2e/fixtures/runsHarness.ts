/**
 * The runs kit has no area of its own: the chat lane mounts it in the thread and the
 * activity lane in its Runs tab. Until then the runs spec mounts it here, in the page,
 * so the two lists of the kit are measured at both widths.
 */
import { createElement } from 'react'
import { createRoot } from 'react-dom/client'
import { RunTree } from '../../../src/features/runs/RunTree'
import { MergeCard } from '../../../src/features/runs/MergeCard'
import { RUNS_LONG, RUNS_SAMPLE } from '../../../src/mocks/v2/runs'

const actions = {
  merge: async () => {},
  decline: async () => {},
  undo: async () => {},
  pending: false,
  error: null,
}

export function mountRuns(container: HTMLElement, variant: 'default' | 'long' = 'default'): void {
  const sample = variant === 'long' ? RUNS_LONG : RUNS_SAMPLE
  const root = createRoot(container)
  root.render(
    createElement(
      'section',
      { className: 'runs-harness' },
      createElement(RunTree, {
        root: sample.tree,
        steps: sample.steps,
        approvals: sample.approvals,
        queueReasons: sample.queueReasons,
        open: { 'run-4f2b': true },
        onToggle: () => {},
        onDecide: async () => {},
      }),
      createElement(MergeCard, {
        runId: sample.tree.id,
        merge: sample.merge,
        mode: 'smart',
        target: 'main',
        actions,
      }),
    ),
  )
}
