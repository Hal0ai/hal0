import { Button, Select, Switch, TextInput } from '../../ui'
import { COPY } from './copy'
import { ALL, NO_FILTERS, isFiltered, type Filters } from './filters'

export interface FilterBarProps {
  filters: Filters
  tenants: string[]
  assignees: string[]
  onChange(next: Filters): void
}

/** Search, tenant, assignee and the three switches above the board; Clear returns every filter to its start. */
export function FilterBar({ filters, tenants, assignees, onChange }: FilterBarProps) {
  const set = (patch: Partial<Filters>) => onChange({ ...filters, ...patch })
  return (
    <div className="bd-filters" role="search">
      <TextInput label={COPY.label.filter} placeholder={COPY.label.filter} value={filters.search} onChange={(v) => set({ search: v })} />
      <Select label={COPY.label.tenant} value={filters.tenant} options={[{ value: ALL, label: COPY.label.allTenants }, ...tenants.map((t) => ({ value: t, label: t }))]} onChange={(v) => set({ tenant: v })} />
      <Select label={COPY.label.assignee} value={filters.assignee} options={[{ value: ALL, label: COPY.label.allAssignees }, ...assignees.map((a) => ({ value: a, label: a }))]} onChange={(v) => set({ assignee: v })} />
      <label className="bd-flt-switch">
        <Switch checked={filters.archived} label={COPY.label.showArchived} onChange={(v) => set({ archived: v })} />
        <span>{COPY.label.showArchived}</span>
      </label>
      <label className="bd-flt-switch">
        <Switch checked={filters.byProfile} label={COPY.label.byProfile} onChange={(v) => set({ byProfile: v })} />
        <span>{COPY.label.byProfile}</span>
      </label>
      <label className="bd-flt-switch">
        <Switch checked={filters.attention} label={COPY.label.attention} onChange={(v) => set({ attention: v })} />
        <span>{COPY.label.attention}</span>
      </label>
      {isFiltered(filters) || filters.byProfile ? (
        <Button variant="ghost" size="sm" onClick={() => onChange(NO_FILTERS)}>
          {COPY.action.clearFilters}
        </Button>
      ) : null}
    </div>
  )
}
