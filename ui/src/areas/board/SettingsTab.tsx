import { BOARD, configKey, useBoardAction, useBoardRead } from '../../api/v2/board'
import { Banner, Field, Select, Switch, Unavailable } from '../../ui'
import { COPY } from './copy'

interface Orchestration {
  orchestrator_profile?: string
  default_assignee?: string
  auto_decompose?: boolean
  auto_promote_children?: boolean
  resolved_orchestrator_profile?: string
  resolved_default_assignee?: string
}

const orchKey = ['board-orchestration'] as const
const profKey = ['board-profiles'] as const

export function SettingsTab() {
  const orch = useBoardRead<Orchestration>(orchKey, BOARD.orchestration)
  const profiles = useBoardRead<string[]>(profKey, BOARD.profiles, { pick: (raw) => ((raw as { profiles?: { name: string }[] } | null)?.profiles ?? []).map((p) => p.name) })
  const cfg = useBoardRead<Record<string, unknown>>(configKey, BOARD.config)
  const act = useBoardAction()
  if (orch.status === 'loading') return null
  if (orch.status === 'fault') return <Unavailable reason={orch.message || String(COPY.text.failed)} retry={orch.retry} />
  const o = orch.data
  const names = profiles.status === 'ok' ? profiles.data : []
  const options = [{ value: '', label: COPY.label.automatic }, ...names.map((n) => ({ value: n, label: n }))]
  const put = async (patch: Partial<Orchestration>) => {
    await act.run('PUT', BOARD.orchestration, patch)
  }
  return (
    <div className="bd-settings">
      {act.error ? <Banner tone="err" title={act.error} /> : null}
      <Field label={COPY.label.orchestrator} tip={String(COPY.tip.orchestrator)}>
        <Select label={COPY.label.orchestrator} value={o.orchestrator_profile ?? ''} options={options} onChange={(v) => void put({ orchestrator_profile: v })} />
      </Field>
      <Field label={COPY.label.defaultAssignee} tip={String(COPY.tip.defaultAssignee)}>
        <Select label={COPY.label.defaultAssignee} value={o.default_assignee ?? ''} options={options} onChange={(v) => void put({ default_assignee: v })} />
      </Field>
      <div className="bd-switch-row">
        <Switch label={COPY.label.autoDecompose} checked={Boolean(o.auto_decompose)} pending={act.pending} onChange={(v) => void put({ auto_decompose: v })} />
        <span>{COPY.label.autoDecompose}</span>
      </div>
      <div className="bd-switch-row">
        <Switch label={COPY.label.autoPromote} checked={Boolean(o.auto_promote_children)} pending={act.pending} onChange={(v) => void put({ auto_promote_children: v })} />
        <span>{COPY.label.autoPromote}</span>
      </div>
      {cfg.status === 'ok' && cfg.data.default_tenant ? <p className="bd-drawer-text">{`${COPY.label.tenant}: ${String(cfg.data.default_tenant)}`}</p> : null}
    </div>
  )
}
