import './Switch.css'

export interface SwitchProps {
  checked: boolean
  label: string
  onChange: (next: boolean) => void
  disabled?: boolean
  pending?: boolean
}

export function Switch({ checked, label, onChange, disabled, pending }: SwitchProps) {
  const off = Boolean(disabled || pending)
  return (
    <button
      type="button"
      role="switch"
      className="u-switch"
      aria-checked={checked}
      aria-label={label}
      data-tip={label}
      disabled={off}
      aria-busy={pending ? true : undefined}
      onClick={() => {
        if (!off) onChange(!checked)
      }}
    >
      <span className="u-switch-knob" />
    </button>
  )
}
