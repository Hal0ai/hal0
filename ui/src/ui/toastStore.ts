import { create } from 'zustand'

export interface ToastItem {
  id: number
  text: string
  undo?: () => void
}

interface ToastState {
  items: ToastItem[]
  push(text: string, undo?: () => void): number
  dismiss(id: number): void
}

let next = 1

export const useToastStore = create<ToastState>((set) => ({
  items: [],
  push(text, undo) {
    const id = next++
    set((s) => ({ items: [...s.items, { id, text, undo }] }))
    return id
  },
  dismiss(id) {
    set((s) => ({ items: s.items.filter((t) => t.id !== id) }))
  },
}))

/** Show a toast; `undo` runs at most once when the person presses Undo. */
export function toast(text: string, undo?: () => void): void {
  useToastStore.getState().push(text, undo)
}
