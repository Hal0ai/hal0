import { act, type ReactElement } from 'react'
import { createRoot } from 'react-dom/client'
import { QueryClient, QueryClientProvider, type QueryKey } from '@tanstack/react-query'
import { areaKey } from '../api/v2'

;(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true

export interface Mounted {
  container: HTMLElement
  text(): string
  q(sel: string): HTMLElement
  all(sel: string): HTMLElement[]
  click(sel: string): Promise<void>
  type(sel: string, value: string): Promise<void>
  unmount(): void
}

/**
 * Mount a node in a fresh QueryClient (retries off). Test files start with `// @vitest-environment happy-dom`.
 * Seeded data is placed where a plain hook and where an area query would read that key.
 */
export function mount(node: ReactElement, opts: { queryData?: [QueryKey, unknown][] } = {}): Mounted {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false }, mutations: { retry: false } } })
  for (const [key, data] of opts.queryData ?? []) {
    client.setQueryData(key, data)
    client.setQueryData(areaKey(key), data)
  }
  const container = document.createElement('div')
  document.body.appendChild(container)
  const root = createRoot(container)
  act(() => root.render(<QueryClientProvider client={client}>{node}</QueryClientProvider>))

  const q = (sel: string): HTMLElement => {
    const el = container.querySelector<HTMLElement>(sel)
    if (!el) throw new Error(`mount.q: no element matches "${sel}"`)
    return el
  }
  return {
    container,
    text: () => container.textContent ?? '',
    q,
    all: (sel) => [...container.querySelectorAll<HTMLElement>(sel)],
    async click(sel) {
      const el = q(sel)
      await act(async () => {
        el.dispatchEvent(new MouseEvent('click', { bubbles: true, cancelable: true }))
      })
    },
    async type(sel, value) {
      const el = q(sel) as HTMLInputElement | HTMLTextAreaElement
      await act(async () => {
        const proto = el instanceof HTMLTextAreaElement ? HTMLTextAreaElement.prototype : HTMLInputElement.prototype
        Object.getOwnPropertyDescriptor(proto, 'value')?.set?.call(el, value)
        el.dispatchEvent(new Event('input', { bubbles: true }))
        el.dispatchEvent(new Event('change', { bubbles: true }))
      })
    },
    unmount() {
      act(() => root.unmount())
      container.remove()
      client.clear()
    },
  }
}
