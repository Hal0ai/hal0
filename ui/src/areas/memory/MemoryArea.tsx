import type { ChangeEvent } from 'react'

export interface MemoryAreaProps {
  value: string
  onChange: (v: string) => void
  label: string
  placeholder?: string
  invalid?: boolean
}

/** A multi-line field for a question or a rule. The shared set has a single-line input only. */
export function MemoryArea({ value, onChange, label, placeholder, invalid }: MemoryAreaProps) {
  return (
    <textarea
      className="u-input mm-area"
      value={value}
      rows={3}
      aria-label={label}
      aria-invalid={invalid ? true : undefined}
      placeholder={placeholder}
      onChange={(e: ChangeEvent<HTMLTextAreaElement>) => onChange(e.target.value)}
    />
  )
}
