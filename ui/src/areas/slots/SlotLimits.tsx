// Slot limits: the global slot policy (`[slots]` in the settings): idle unload, memory pressure, slot count and port range.
import { useState } from 'react'
import { useAreaMutation, useAreaQuery } from '../../api/v2'
import { Banner, Button, Field, Modal, Switch, TextInput, toast } from '../../ui'
import { COPY, say } from './copy'

/** The `[slots]` section as the settings route answers it (SlotsConfig). */
export interface SlotsSettings {
  max_slots?: number
  port_range_start?: number
  port_range_end?: number
  idle_timeout_s?: number
  evict_pressure_mb?: number
  preload_evict_enabled?: boolean
}

export const SETTINGS_ROUTE = '/api/settings'

interface Form {
  idle: string
  pressure: string
  evict: boolean
  max: string
  start: string
  end: string
}

const toForm = (s: SlotsSettings): Form => ({
  idle: String(s.idle_timeout_s ?? 300),
  pressure: String(s.evict_pressure_mb ?? 8192),
  evict: s.preload_evict_enabled ?? true,
  max: String(s.max_slots ?? 0),
  start: String(s.port_range_start ?? ''),
  end: String(s.port_range_end ?? ''),
})

const whole = (v: string): number | null => (/^\d+$/.test(v.trim()) ? Number(v) : null)

/** What is wrong with the form, or null when it can be saved. */
export function limitsProblem(f: Form): string | null {
  const [idle, pressure, max, start, end] = [whole(f.idle), whole(f.pressure), whole(f.max), whole(f.start), whole(f.end)]
  if (idle === null || pressure === null || max === null) return say('limitsWhole')
  if (start === null || end === null || start < 1024 || end > 65535) return say('limitsPorts')
  if (start > end) return say('limitsPortOrder')
  return null
}

function LimitsModal({ saved, onClose }: { saved: SlotsSettings; onClose(): void }) {
  const [form, setForm] = useState<Form>(toForm(saved))
  const [error, setError] = useState<string | null>(null)
  const save = useAreaMutation<{ slots: SlotsSettings }>('PUT', () => SETTINGS_ROUTE, { invalidate: [['settings']] })
  const problem = limitsProblem(form)
  const set = (k: keyof Form) => (v: string) => setForm((f) => ({ ...f, [k]: v }))

  const submit = async () => {
    if (problem || save.pending) return
    setError(null)
    try {
      await save.run({
        slots: {
          idle_timeout_s: Number(form.idle),
          evict_pressure_mb: Number(form.pressure),
          preload_evict_enabled: form.evict,
          max_slots: Number(form.max),
          port_range_start: Number(form.start),
          port_range_end: Number(form.end),
        },
      })
      toast(say('limitsSaved'))
      onClose()
    } catch (e) {
      setError(e instanceof Error && e.message ? e.message : say('limitsFailed'))
    }
  }

  return (
    <Modal
      title={COPY.label.slotLimits}
      open
      onClose={onClose}
      footer={
        <>
          <Button variant="ghost" onClick={onClose}>{COPY.action.cancel}</Button>
          <Button variant="primary" pending={save.pending} disabled={problem !== null} onClick={() => void submit()}>{COPY.action.save}</Button>
        </>
      }
    >
      {error ? <Banner tone="err" title={error} /> : null}
      <Field label={COPY.label.idleUnload} tip={COPY.tip.idleUnload} error={problem && whole(form.idle) === null ? problem : undefined}>
        <TextInput value={form.idle} onChange={set('idle')} mono label={COPY.label.idleUnload} />
      </Field>
      <Field label={COPY.label.memoryPressure} tip={COPY.tip.memoryPressure}>
        <TextInput value={form.pressure} onChange={set('pressure')} mono label={COPY.label.memoryPressure} />
      </Field>
      <Switch checked={form.evict} label={COPY.label.evictOnLoad} onChange={(v) => setForm((f) => ({ ...f, evict: v }))} />
      <Field label={COPY.label.maxSlots} tip={COPY.tip.maxSlots}>
        <TextInput value={form.max} onChange={set('max')} mono label={COPY.label.maxSlots} />
      </Field>
      <Field label={COPY.label.portStart} error={problem && whole(form.idle) !== null && whole(form.pressure) !== null && whole(form.max) !== null ? problem : undefined}>
        <TextInput value={form.start} onChange={set('start')} mono label={COPY.label.portStart} />
      </Field>
      <Field label={COPY.label.portEnd}>
        <TextInput value={form.end} onChange={set('end')} mono label={COPY.label.portEnd} />
      </Field>
    </Modal>
  )
}

/** The button under the slots that opens the limits; it reads the saved values when opened. */
export function SlotLimits() {
  const [open, setOpen] = useState(false)
  const settings = useAreaQuery<{ slots?: SlotsSettings }>(['settings'], SETTINGS_ROUTE, { enabled: open })
  return (
    <>
      <Button variant="ghost" size="sm" icon="tool" onClick={() => setOpen(true)}>{COPY.label.slotLimits}</Button>
      {open && settings.status === 'ok' ? <LimitsModal saved={settings.data.slots ?? {}} onClose={() => setOpen(false)} /> : null}
      {open && settings.status === 'unavailable' ? (
        <Modal title={COPY.label.slotLimits} open onClose={() => setOpen(false)}>
          <Banner tone="err" title={settings.reason} />
        </Modal>
      ) : null}
    </>
  )
}

