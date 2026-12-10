// Start or restart an NPU slot, and turn the backend's 409 `slot.npu_conflict` into a confirm (#4628),
// ported from the 1.9 useNpuConflictStart.jsx. The NPU holds one engine at a time: starting a per-op
// ggml-xdna slot while FLM is up (or the reverse) is refused. Confirming retries once with
// `unload_npu_holder`, which makes the backend unload the holder first. Only this click passes the flag.
import { useRef, useState, type ReactNode } from 'react'
import { useAreaMutation } from '../../api/v2'
import { ConfirmModal, toast } from '../../ui'
import { COPY } from './copy'
import { npuConflictCopy, npuConflictFromError, type NpuConflict } from './npuConflict'
import { ROUTES } from './rows'

export type StartKind = 'load' | 'restart'
/** `ok` the start went through, `prompted` a confirm took over, `blocked` the NPU is busy loading. */
export type StartResult = 'ok' | 'prompted' | 'blocked'

interface StartBody {
  name: string
  kind: StartKind
  unload: boolean
}

interface Ask {
  name: string
  kind: StartKind
  conflict: NpuConflict
  onSettled?: () => void
}

export function useNpuStart(): { run(name: string, kind: StartKind, opts?: { onSettled?: () => void }): Promise<StartResult>; dialog: ReactNode } {
  const post = useAreaMutation<StartBody>('POST', (b) => (b.kind === 'restart' ? ROUTES.restart(b.name) : ROUTES.load(b.name)), {
    invalidate: [['slots'], ['npu-occupancy']],
    body: (b) => (b.unload ? { unload_npu_holder: true } : undefined),
  })
  const [ask, setAsk] = useState<Ask | null>(null)
  // Ref mirror of `ask`: a second run() in the same tick must see the open dialog.
  const asking = useRef(false)

  const run = async (name: string, kind: StartKind, opts: { onSettled?: () => void } = {}): Promise<StartResult> => {
    // One dialog at a time: a second start while it is open must not replace it.
    if (asking.current) return 'prompted'
    try {
      await post.run({ name, kind, unload: false })
      return 'ok'
    } catch (err) {
      const conflict = npuConflictFromError(err)
      if (!conflict) throw err
      if (conflict.pending) {
        toast(err instanceof Error ? err.message : COPY.tip.npuBusy)
        return 'blocked'
      }
      asking.current = true
      setAsk({ name, kind, conflict, onSettled: opts.onSettled })
      return 'prompted'
    }
  }

  const close = () => {
    const a = ask
    asking.current = false
    setAsk(null)
    a?.onSettled?.()
  }
  const copy = ask ? npuConflictCopy(ask.conflict) : null
  const dialog = ask && copy ? (
    <ConfirmModal
      open
      title={copy.title}
      purpose={copy.body}
      confirmLabel={copy.confirmLabel}
      onClose={close}
      onConfirm={async () => {
        await post.run({ name: ask.name, kind: ask.kind, unload: true })
      }}
    >
      <p className="slots-note">{COPY.tip.npuNothingUnloaded}</p>
    </ConfirmModal>
  ) : null

  return { run, dialog }
}
