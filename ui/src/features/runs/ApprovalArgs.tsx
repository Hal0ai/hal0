import type { ApprovalRequest } from '../../api/v2/types'
import { COPY, copyText } from './copy'
import './runs.css'

function show(value: unknown): string {
  try {
    const s = JSON.stringify(value)
    return s === undefined ? String(value) : s
  } catch {
    return String(value)
  }
}

/** Split an approval's args into target rows (in `targetArgs` order), the rest (in the agent's order) and the full JSON. */
export function approvalArgParts(args: Record<string, unknown> | undefined, targetArgs: string[] | undefined) {
  const a = args && typeof args === 'object' ? args : {}
  const has = (k: string) => Object.prototype.hasOwnProperty.call(a, k)
  const targetKeys = [...new Set(Array.isArray(targetArgs) ? targetArgs : [])].filter(has)
  const targets = targetKeys.map((k): [string, string] => [k, show(a[k])])
  const rest = Object.keys(a)
    .filter((k) => !targetKeys.includes(k))
    .map((k): [string, string] => [k, show(a[k])])
  let full: string
  try {
    full = JSON.stringify(a, null, 2)
  } catch {
    full = '[unserialisable arguments]'
  }
  return { targets, rest, full }
}

/** The "runs as" line of a memory call; null when the call says nothing about it and is not a memory call. */
export function runsAsLabel(approval: Pick<ApprovalRequest, 'tool' | 'runs_as'>): string | null {
  const r = approval.runs_as
  if (!r) return approval.tool.startsWith('memory_') ? copyText('runsAsUnknown') : null
  return r.private ? `Runs as ${r.identity}, private mode` : `Runs as ${r.identity}`
}

/**
 * Everything the call will run. The agent orders its own arguments, so the ones that pick the
 * target come first and whole; nothing sits behind the summary the server wrote.
 */
export function ApprovalArgs({ args, targetArgs }: { args?: Record<string, unknown>; targetArgs?: string[] }) {
  const { targets, rest, full } = approvalArgParts(args, targetArgs)
  if (targets.length === 0 && rest.length === 0) {
    return (
      <div className="apx">
        <span className="apx-k">{copyText('noArguments')}</span>
      </div>
    )
  }
  return (
    <div className="apx">
      {targets.map(([k, v]) => (
        <div key={`t:${k}`} className="apx-row apx-target">
          <span className="apx-k">{k}</span>
          <span className="apx-v">{v}</span>
        </div>
      ))}
      {rest.map(([k, v]) => (
        <div key={`r:${k}`} className="apx-row">
          <span className="apx-k">{k}</span>
          <span className="apx-v" title={v}>{v}</span>
        </div>
      ))}
      <details className="apx-full">
        <summary>{copyText('fullArguments')}</summary>
        <pre>{full}</pre>
      </details>
    </div>
  )
}

/** The runs-as line, or nothing. */
export function RunsAs({ approval }: { approval: ApprovalRequest }) {
  const label = runsAsLabel(approval)
  return label ? (
    <span className="apx-runs-as" data-tip={COPY.tip.runsAs}>
      {label}
    </span>
  ) : null
}
