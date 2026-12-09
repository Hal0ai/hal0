import { useState, type DragEvent } from 'react'
import { Icon } from './Icon'
import './Overlay.css'

export interface DropZoneProps {
  /** Accessible name of the file input. */
  label: string
  /** The line inside the zone before a file is chosen. */
  hint: string
  /** The chosen file's name, once there is one. */
  fileName?: string | null
  accept?: string
  disabled?: boolean
  onFile: (file: File | undefined) => void
}

/** A file picker as a drop zone: click to browse, or drop a file on it. */
export function DropZone({ label, hint, fileName, accept, disabled, onFile }: DropZoneProps) {
  const [over, setOver] = useState(false)
  const drop = (e: DragEvent<HTMLLabelElement>) => {
    e.preventDefault()
    setOver(false)
    if (!disabled) onFile(e.dataTransfer.files?.[0])
  }
  return (
    <label
      className={`u-drop${over ? ' u-drop-over' : ''}${fileName ? ' u-drop-has' : ''}${disabled ? ' u-drop-off' : ''}`}
      onDragOver={(e) => {
        e.preventDefault()
        if (!disabled) setOver(true)
      }}
      onDragLeave={() => setOver(false)}
      onDrop={drop}
    >
      <Icon name={fileName ? 'file' : 'plus'} />
      <span className="u-drop-text">{fileName ?? hint}</span>
      <input className="u-drop-input" type="file" accept={accept} aria-label={label} disabled={disabled} onChange={(e) => onFile(e.target.files?.[0])} />
    </label>
  )
}
