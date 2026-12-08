import { Icon } from './Icon'
import type { IconName } from './icons'
import './Button.css'

export interface IconButtonProps {
  icon: IconName
  label: string
  onClick?: () => void
  pending?: boolean
}

export function IconButton({ icon, label, onClick, pending }: IconButtonProps) {
  return (
    <button
      type="button"
      className="u-iconbtn"
      aria-label={label}
      data-tip={label}
      disabled={pending}
      aria-busy={pending ? true : undefined}
      onClick={() => {
        if (!pending) onClick?.()
      }}
    >
      <Icon name={icon} />
    </button>
  )
}
