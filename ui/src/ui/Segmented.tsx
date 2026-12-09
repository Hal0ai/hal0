import './Switch.css'

export interface SegmentedProps<T extends string> {
  label: string
  value: T
  options: { value: T; label: string; tip?: string }[]
  onChange: (v: T) => void
  /** `fill` stretches the options across the row; only the chat area uses it. */
  variant?: 'fill'
  /** `tabs` marks the row as a tab list (role=tab, aria-selected) for rows that switch a whole panel. */
  as?: 'tabs'
}

export function Segmented<T extends string>({ label, value, options, onChange, variant, as }: SegmentedProps<T>) {
  const tabs = as === 'tabs'
  return (
    <div className="u-seg" data-variant={variant} role={tabs ? 'tablist' : 'group'} aria-label={label}>
      {options.map((o) => (
        <button
          key={o.value}
          type="button"
          className="u-seg-opt"
          role={tabs ? 'tab' : undefined}
          aria-pressed={tabs ? undefined : o.value === value}
          aria-selected={tabs ? o.value === value : undefined}
          data-tip={o.tip}
          onClick={() => onChange(o.value)}
        >
          {o.label}
        </button>
      ))}
    </div>
  )
}
