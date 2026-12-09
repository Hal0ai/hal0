import { Icon, Menu, count } from '../../ui'
import { bankLabel, type BankRow } from '../../api/v2/memory'
import { COPY, text } from './copy'

export interface BankPickerProps {
  banks: BankRow[]
  /** The id of the bank shown. */
  bank: string
  onBank: (id: string) => void
  /** The figure on the button when the bank is not in the list yet. */
  fallbackCount?: number
}

/** The bank picker: one button that opens a menu of banks. Used by every tab that shows one bank. */
export function BankPicker({ banks, bank, onBank, fallbackCount = 0 }: BankPickerProps) {
  const current = banks.find((b) => b.id === bank)
  const name = current ? bankLabel(current) : bank
  return (
    <Menu
      label={COPY.label.bank}
      trigger={
        <button type="button" className="u-btn u-btn-ghost u-btn-sm mm-bankpick" aria-label={text.bankPick(name)} data-tip={text.bankPick(name)}>
          <Icon name="bank" />
          <span>{name}</span>
          <span className="mm-count">{count(current?.memories ?? fallbackCount)}</span>
          <Icon name="caret" />
        </button>
      }
      items={banks.map((b) => ({
        key: b.id,
        label: `${bankLabel(b)} · ${count(b.memories)}`,
        icon: b.id === bank ? 'ok' : undefined,
        onSelect: () => onBank(b.id),
      }))}
    />
  )
}
