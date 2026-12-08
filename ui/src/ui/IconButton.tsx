import { Icon } from './Icon'
import type { IconName } from './icons'
import './Button.css'

export interface IconButtonProps {
  icon: IconName
  label: string
  onClick?: () => void
  pending?: boolean
  /** Why the button is disabled. The tip says it; the button stays disabled. */
  disabledReason?: string
}

export function IconButton({ icon, label, onClick, pending, disabledReason }: IconButtonProps) {
  const off = pending || disabledReason !== undefined
  return (
    <button
      type="button"
      className="u-iconbtn"
      aria-label={label}
      data-tip={disabledReason ?? label}
      disabled={off}
      aria-busy={pending ? true : undefined}
      onClick={() => {
        if (!off) onClick?.()
      }}
    >
      <Icon name={icon} />
    </button>
  )
}
