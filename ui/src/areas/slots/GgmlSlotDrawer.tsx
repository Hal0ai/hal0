// The drawer around the ggml-xdna slot form, opened from the NPU tab (create or edit), ported from
// the 1.9 GgmlSlotDrawer.jsx. The Slots drawer carries the form's engine variant in its own chrome.
import { Drawer } from '../../ui'
import { COPY } from './copy'
import { GgmlSlotForm } from './GgmlSlotForm'
import type { NpuSlot } from './npuSlots'

export interface GgmlDrawerState {
  open: boolean
  mode: 'create' | 'edit'
  slot?: NpuSlot
  initialModel?: string
}

export const GGML_DRAWER_CLOSED: GgmlDrawerState = { open: false, mode: 'create' }

export function GgmlSlotDrawer({ state, onClose }: { state: GgmlDrawerState; onClose(): void }) {
  return (
    <Drawer open={state.open} onClose={onClose} title={state.mode === 'create' ? COPY.label.ggNewSlot : state.slot?.name ?? ''}>
      {state.open ? <GgmlSlotForm key={`${state.mode}:${state.slot?.name ?? ''}:${state.initialModel ?? ''}`} mode={state.mode} slot={state.slot} initialModel={state.initialModel} onDone={onClose} /> : null}
    </Drawer>
  )
}
