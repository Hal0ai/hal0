import './Switch.css'

export interface SegmentedProps<T extends string> {
  label: string
  value: T
  options: { value: T; label: string; tip?: string }[]
  onChange: (v: T) => void
  /** `fill` stretches the options across the row; only the chat area uses it. */
  variant?: 'fill'
}

export function Segmented<T extends string>({ label, value, options, onChange, variant }: SegmentedProps<T>) {
  return (
    <div className="u-seg" data-variant={variant} role="group" aria-label={label}>
      {options.map((o) => (
        <button
          key={o.value}
          type="button"
          className="u-seg-opt"
          aria-pressed={o.value === value}
          data-tip={o.tip}
          onClick={() => onChange(o.value)}
        >
          {o.label}
        </button>
      ))}
    </div>
  )
}
