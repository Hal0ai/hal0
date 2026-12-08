import { useState } from 'react'
import { create } from 'zustand'

/**
 * How a setting takes effect: at once, after one service restarts, or after hal0
 * itself restarts. The class comes from the backend apply-plan registry
 * (`GET /api/settings/apply-plan`), never from a table in this area.
 */
export type ApplyClass = 'now' | 'service' | 'hal0'

/** The backend's own classes, as the apply-plan registry names them. */
export type BackendApplyClass = 'immediate' | 'service-restart' | 'manual-restart'

export const applyClassOf = (cls: BackendApplyClass | null | undefined): ApplyClass => {
  if (cls === 'service-restart') return 'service'
  if (cls === 'manual-restart') return 'hal0'
  return 'now'
}

export interface PendingChange {
  key: string
  section: string
  label: string
  applyClass: ApplyClass
  service?: string
  value: unknown
  /** Writes this change to the box. Kept with the change so the bar can apply it from any section. */
  apply: (value: unknown) => Promise<void>
}

interface PendingState {
  pending: PendingChange[]
  add(c: PendingChange): void
  remove(key: string): void
  clear(): void
  all(): PendingChange[]
}

/** The changes waiting to be applied. It survives leaving the area. */
export const usePendingStore = create<PendingState>((set, get) => ({
  pending: [],
  add: (c) => set((s) => ({ pending: [...s.pending.filter((p) => p.key !== c.key), c] })),
  remove: (key) => set((s) => ({ pending: s.pending.filter((p) => p.key !== key) })),
  clear: () => set({ pending: [] }),
  all: () => get().pending,
}))

export const usePending = (): PendingChange[] => usePendingStore((s) => s.pending)

export interface SettingSpec<T> {
  key: string
  section: string
  label: string
  saved: T
  applyClass: ApplyClass
  service?: string
}

export interface Setting<T> {
  /** The value the control shows: the pending one when there is one, else the saved one. */
  value: T
  dirty: boolean
  busy: boolean
  error: string | null
  /** Resolves false when the box refused the write; `error` then says why. */
  set(v: T): Promise<boolean>
}

/**
 * One setting control. A change that applies at once is written to the box
 * right away; a change that needs a restart waits in the bar.
 */
export function useSetting<T>(spec: SettingSpec<T>, apply: (v: T) => Promise<void>): Setting<T> {
  const pending = usePending()
  const entry = pending.find((p) => p.key === spec.key)
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState<string | null>(null)

  const set = async (v: T): Promise<boolean> => {
    if (spec.applyClass === 'now') {
      setBusy(true)
      setError(null)
      try {
        await apply(v)
        return true
      } catch (e) {
        setError(e instanceof Error && e.message ? e.message : String(e))
        return false
      } finally {
        setBusy(false)
      }
    }
    usePendingStore.getState().add({
      key: spec.key,
      section: spec.section,
      label: spec.label,
      applyClass: spec.applyClass,
      service: spec.service,
      value: v,
      apply: (x) => apply(x as T),
    })
    return true
  }

  return {
    value: (entry ? entry.value : spec.saved) as T,
    dirty: Boolean(entry),
    busy,
    error,
    set,
  }
}

/** Fill `{name}` placeholders in a copy template. */
export const fill = (template: string, values: Record<string, string | number>): string =>
  Object.entries(values).reduce((s, [k, v]) => s.replace(`{${k}}`, String(v)), template)
