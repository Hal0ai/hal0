import type { ReactNode } from 'react'
import './Field.css'

export interface FieldProps {
  label: string
  tip?: string
  error?: string
  children?: ReactNode
}

export function Field({ label, tip, error, children }: FieldProps) {
  return (
    <label className="u-field">
      <span className="u-field-label" data-tip={tip}>
        {label}
      </span>
      {children}
      {error ? (
        <span className="u-field-error" role="alert">
          {error}
        </span>
      ) : null}
    </label>
  )
}

export interface TextInputProps {
  value: string
  onChange: (v: string) => void
  placeholder?: string
  mono?: boolean
  invalid?: boolean
  readOnly?: boolean
  label?: string
  /** A secret: shown as dots, never spell-checked, and the browser may offer to fill it. */
  secret?: boolean
  autoComplete?: string
  autoFocus?: boolean
  disabled?: boolean
  /** Fires when the person is done typing: on leaving the field, and on Enter. */
  onCommit?: () => void
}

export function TextInput({ value, onChange, placeholder, mono, invalid, readOnly, label, secret, autoComplete, autoFocus, disabled, onCommit }: TextInputProps) {
  return (
    <input
      className={`u-input${mono ? ' mono' : ''}`}
      type={secret ? 'password' : undefined}
      value={value}
      placeholder={placeholder}
      aria-label={label}
      aria-invalid={invalid ? true : undefined}
      readOnly={readOnly}
      disabled={disabled}
      autoComplete={autoComplete}
      autoFocus={autoFocus}
      spellCheck={secret ? false : undefined}
      onChange={(e) => onChange(e.target.value)}
      onBlur={onCommit}
      onKeyDown={onCommit ? (e) => e.key === 'Enter' && onCommit() : undefined}
    />
  )
}

export interface SelectProps<T extends string> {
  label: string
  value: T
  options: { value: T; label: string }[]
  onChange: (v: T) => void
}

export function Select<T extends string>({ label, value, options, onChange }: SelectProps<T>) {
  return (
    <select className="u-input" aria-label={label} value={value} onChange={(e) => onChange(e.target.value as T)}>
      {options.map((o) => (
        <option key={o.value} value={o.value}>
          {o.label}
        </option>
      ))}
    </select>
  )
}
