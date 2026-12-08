import './Tabs.css'

export interface TabsProps<T extends string> {
  label: string
  value: T
  tabs: { value: T; label: string; count?: number; attention?: boolean; badge?: string; separate?: boolean }[]
  onChange: (v: T) => void
}

export function Tabs<T extends string>({ label, value, tabs, onChange }: TabsProps<T>) {
  return (
    <div className="u-tabs" role="tablist" aria-label={label}>
      {tabs.map((t) => (
        <button
          key={t.value}
          type="button"
          role="tab"
          className={`u-tab${t.separate ? ' u-tab-sep' : ''}`}
          aria-selected={t.value === value}
          data-attention={t.attention ? 'true' : undefined}
          onClick={() => onChange(t.value)}
        >
          {t.label}
          {t.count !== undefined ? <span className="u-tab-count">{t.count}</span> : null}
          {t.badge ? <span className="u-tab-badge">{t.badge}</span> : null}
        </button>
      ))}
    </div>
  )
}
