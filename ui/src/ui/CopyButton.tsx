import { copyTextToClipboard } from '../lib/clipboard'
import { IconButton } from './IconButton'
import { toast } from './toastStore'

export interface CopyButtonProps {
  value: string
  label: string
}

export const COPY_OK = 'Copied'
export const COPY_FAILED = 'Copy failed'

/** Copy `value`; the result is reported as it happened, never assumed. */
export async function copyWithToast(value: string): Promise<void> {
  const ok = await copyTextToClipboard(value)
  toast(ok ? COPY_OK : COPY_FAILED)
}

export function CopyButton({ value, label }: CopyButtonProps) {
  return <IconButton icon="copy" label={label} onClick={() => void copyWithToast(value)} />
}
