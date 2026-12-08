// A multi-line field. The shared set has a single-line input only, so the chat area brings its
// own text area.
import type { ChangeEvent } from 'react'

export interface TextAreaProps {
  value: string
  onChange: (v: string) => void
  label: string
  placeholder?: string
  rows?: number
}

export function TextArea({ value, onChange, label, placeholder, rows = 3 }: TextAreaProps) {
  return (
    <textarea
      className="chat-area"
      value={value}
      rows={rows}
      aria-label={label}
      placeholder={placeholder}
      onChange={(e: ChangeEvent<HTMLTextAreaElement>) => onChange(e.target.value)}
    />
  )
}
