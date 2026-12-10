// The chips and the sort that narrow the on-box Models list. Logic is in modelList.ts.
import { IconButton, Select } from '../../ui'
import { COPY } from './copy'
import { filterActive, toggle, KIND_CHIPS, RUNS_ON_CHIPS, STATE_CHIPS, type KindId, type ListFilter, type RunsOnId, type SortDir, type SortField, type StateId } from './modelList'

const KIND_LABEL: Record<KindId, string> = {
  mtp: COPY.label.kindMtp,
  drafter: COPY.label.kindDrafter,
  moe: COPY.label.kindMoe,
  dense: COPY.label.kindDense,
  embed: COPY.label.kindEmbed,
  rerank: COPY.label.kindRerank,
  voice: COPY.label.kindVoice,
  vision: COPY.label.vision,
}
const RUNS_LABEL: Record<RunsOnId, string> = { gpu: COPY.label.runsGpu, cpu: COPY.label.runsCpu, npu: COPY.label.runsNpu }
const STATE_LABEL: Record<StateId, string> = { inuse: COPY.label.chipInUse, update: COPY.label.chipUpdate }

function Chips<T extends string>({ label, ids, names, picked, onChange }: { label: string; ids: T[]; names: Record<T, string>; picked: T[]; onChange(next: T[]): void }) {
  return (
    <span className="slots-fchips" role="group" aria-label={label}>
      {ids.map((id) => (
        <button key={id} type="button" className="slots-fchip" aria-pressed={picked.includes(id)} onClick={() => onChange(toggle(picked, id))}>
          {names[id]}
        </button>
      ))}
    </span>
  )
}

export interface ModelFiltersProps {
  filter: ListFilter
  onFilter(next: ListFilter): void
  field: SortField
  dir: SortDir
  onSort(field: SortField, dir: SortDir): void
}

export function ModelFilters({ filter, onFilter, field, dir, onSort }: ModelFiltersProps) {
  return (
    <div className="slots-bar slots-filters" data-tip={COPY.tip.filterTip}>
      <Chips label={COPY.label.filterModels} ids={KIND_CHIPS.map((c) => c.id)} names={KIND_LABEL} picked={filter.kind} onChange={(kind) => onFilter({ ...filter, kind })} />
      <Chips label={COPY.label.runsOn} ids={RUNS_ON_CHIPS} names={RUNS_LABEL} picked={filter.runsOn} onChange={(runsOn) => onFilter({ ...filter, runsOn })} />
      <Chips label={COPY.label.chipInUse} ids={STATE_CHIPS} names={STATE_LABEL} picked={filter.state} onChange={(state) => onFilter({ ...filter, state })} />
      {filterActive(filter) ? (
        <button type="button" className="slots-fchip slots-fchip-clear" onClick={() => onFilter({ kind: [], runsOn: [], state: [] })}>
          {COPY.label.clearFilters}
        </button>
      ) : null}
      <span className="slots-sort">
        <Select<SortField>
          label={COPY.label.sortBy}
          value={field}
          options={[
            { value: 'name', label: COPY.label.sortName },
            { value: 'size', label: COPY.label.sortSize },
            { value: 'params', label: COPY.label.sortParams },
            { value: 'added', label: COPY.label.sortAdded },
          ]}
          onChange={(f) => onSort(f, dir)}
        />
        <IconButton icon={dir === 'asc' ? 'up' : 'down'} label={dir === 'asc' ? COPY.tip.sortAsc : COPY.tip.sortDesc} onClick={() => onSort(field, dir === 'asc' ? 'desc' : 'asc')} />
      </span>
    </div>
  )
}
