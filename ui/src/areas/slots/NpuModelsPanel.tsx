// The NPU Models sub-tab (#4628): the GGUF chat models with their ggml-xdna NPU fit and the slots
// that use them. Ported from the 1.9 NpuModelsPanel.jsx. FLM models are chosen on the FLM lane,
// not listed here. "New slot" opens the ggml-xdna slot drawer with the model picked.
import { useMemo } from 'react'
import { useAreaQuery } from '../../api/v2'
import { Button, Chip, EmptyState, Unavailable, bytes } from '../../ui'
import { COPY, say } from './copy'
import { fitMap, ggufNpuRows } from './npuPanels'
import { XdnaFitChips } from './XdnaFitChips'

export const NPU_MODEL_ROUTES = { fit: '/api/runners/xdna/fit', models: '/api/models', slots: '/api/slots' } as const

export interface NpuModelsPanelProps {
  xdnaSlots: ReadonlySet<string>
  onOpenSlot(name: string): void
  /** Open the create drawer with this model; absent, rows carry no New slot button. */
  onNewSlot?(model: string): void
  /** The ggml-xdna image is not pulled, so a slot cannot be made yet. */
  imageMissing?: boolean
}

export function NpuModelsPanel({ xdnaSlots, onOpenSlot, onNewSlot, imageMissing = false }: NpuModelsPanelProps) {
  const fitQ = useAreaQuery<ReturnType<typeof fitMap>>(['xdna-fit'], NPU_MODEL_ROUTES.fit, { select: fitMap })
  const modelsQ = useAreaQuery<{ models?: unknown[] }>(['models'], NPU_MODEL_ROUTES.models)
  const slotsQ = useAreaQuery<unknown[]>(['slots'], NPU_MODEL_ROUTES.slots)
  const rows = useMemo(
    () => (fitQ.status === 'ok' ? ggufNpuRows(modelsQ.status === 'ok' ? modelsQ.data.models : [], fitQ.data, slotsQ.status === 'ok' ? slotsQ.data : [], xdnaSlots) : []),
    [fitQ, modelsQ, slotsQ, xdnaSlots],
  )

  if (fitQ.status === 'unavailable') return <Unavailable reason={say('npuFitFailed')} retry={fitQ.retry} />
  if (fitQ.status === 'loading') return <p className="slots-note" role="status">{say('npuLoading')}</p>
  return (
    <section className="slots-npu-panel" data-testid="npu-models" aria-label={COPY.label.npuModels}>
      <h3 className="slots-npu-head" data-tip={COPY.tip.npuFitHead} tabIndex={0}>{COPY.label.npuModels}</h3>
      {rows.length === 0 ? <EmptyState title={say('npuNoGguf')} /> : null}
      {rows.map((r) => (
        <div key={r.id} className="slots-npu-row" data-testid={`gguf-row-${r.id}`}>
          <span className="slots-npu-name">{r.id}</span>
          <span data-testid={`gguf-arch-${r.id}`}><Chip>{r.arch ?? '–'}</Chip></span>
          <Chip>{r.bytes === null ? '–' : bytes(r.bytes)}</Chip>
          <XdnaFitChips row={{ xdna_path: r.fit, reason: r.reason }} testid={`gguf-${r.id}`} />
          {r.usedBy.map((n) => (
            <button key={n} type="button" className="slots-npu-used" data-testid={`gguf-used-${r.id}-${n}`} onClick={() => onOpenSlot(n)}>{n}</button>
          ))}
          {onNewSlot ? <Button variant="ghost" size="sm" icon="plus" disabled={imageMissing} tip={imageMissing ? say('npuImageMissing') : undefined} onClick={() => onNewSlot(r.id)}>{COPY.label.newSlot}</Button> : null}
        </div>
      ))}
    </section>
  )
}
