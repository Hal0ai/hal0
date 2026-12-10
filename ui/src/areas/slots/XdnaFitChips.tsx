// The ggml-xdna fit as chips: a fit chip, one chip naming what keeps a per-op model off the
// fused path, and a "copy fix" button when a requantize fixes it. Ported from the 1.9
// XdnaFitChips.jsx; full reasons live in the tooltips.
import { Chip, copyWithToast } from '../../ui'
import { COPY } from './copy'
import { GGML_REQUANT_CMD, xdnaBlocker, type FitPath } from './npuPanels'

export interface XdnaFitChipsProps {
  row: { xdna_path: FitPath; reason?: string } | null | undefined
  /** Test-id stem: `<stem>-fit`, `<stem>-why`, `<stem>-fix`. */
  testid: string
}

export function XdnaFitChips({ row, testid }: XdnaFitChipsProps) {
  const path = row?.xdna_path ?? null
  const blocker = xdnaBlocker(row)
  const tone = path === 'fused' ? 'ok' : path === 'per-op' ? 'warn' : undefined
  const tip = path === 'fused' ? COPY.tip.fitFused : path === 'per-op' ? COPY.tip.fitPerOp : row?.reason || COPY.tip.fitNone
  return (
    <>
      <span data-testid={`${testid}-fit`} data-fit={path ?? 'none'}>
        <Chip tone={tone} tip={tip}>{path === 'fused' ? '✓ fused' : path ?? '–'}</Chip>
      </span>
      {blocker ? (
        <span data-testid={`${testid}-why`}>
          <Chip tip={blocker.title}>{blocker.label}</Chip>
        </span>
      ) : path === 'per-op' && row?.reason ? (
        <span data-testid={`${testid}-why`}>
          <Chip tip={row.reason}>?</Chip>
        </span>
      ) : null}
      {blocker?.fix ? (
        <button type="button" className="slots-npu-fix" data-testid={`${testid}-fix`} data-tip={`${COPY.tip.requantFix}: ${GGML_REQUANT_CMD}`} onClick={() => void copyWithToast(GGML_REQUANT_CMD)}>
          {COPY.action.copyFix}
        </button>
      ) : null}
    </>
  )
}
