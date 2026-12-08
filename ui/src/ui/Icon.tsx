import type { JSX } from 'react'
import { ICON_PATHS, type IconName } from './icons'
import './Icon.css'

/** One icon; strokes follow the text colour. */
export function Icon({ name }: { name: IconName }): JSX.Element {
  return (
    <svg
      className="u-icon"
      viewBox="0 0 24 24"
      fill="none"
      stroke="currentColor"
      strokeWidth="1.8"
      strokeLinecap="round"
      strokeLinejoin="round"
      aria-hidden="true"
      focusable="false"
      dangerouslySetInnerHTML={{ __html: ICON_PATHS[name] }}
    />
  )
}
