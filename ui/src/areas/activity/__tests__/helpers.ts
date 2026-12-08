// Test helpers for the Activity area: a fetch stub that answers the kept routes
// and an EventSource stub (happy-dom has none, and the log hooks open one).

type Routes = Record<string, unknown>

const notFound = () =>
  new Response(JSON.stringify({ error: { code: 'not_found', message: 'Not found' } }), {
    status: 404,
    headers: { 'Content-Type': 'application/json' },
  })

/** Answer the given paths with JSON; every other path answers 404. Returns a restore function. */
export function stubFetch(routes: Routes, calls: string[] = []): () => void {
  const original = globalThis.fetch
  globalThis.fetch = (async (input: RequestInfo | URL) => {
    const raw = typeof input === 'string' ? input : input instanceof URL ? input.href : (input as Request).url
    calls.push(raw)
    const path = raw.split('?')[0]
    const body = routes[path]
    if (body === undefined) return notFound()
    return new Response(JSON.stringify(body), { status: 200, headers: { 'Content-Type': 'application/json' } })
  }) as typeof globalThis.fetch
  return () => {
    globalThis.fetch = original
  }
}

export interface StubEventSource {
  url: string
  emit(frame: unknown): void
}

/** A fake EventSource the tests can push frames into. Returns the instances and a restore function. */
export function stubEventSource(): { instances: StubEventSource[]; restore(): void } {
  const original = (globalThis as { EventSource?: unknown }).EventSource
  const instances: StubEventSource[] = []
  class Stub extends EventTarget {
    static CONNECTING = 0
    static OPEN = 1
    static CLOSED = 2
    CONNECTING = 0
    OPEN = 1
    CLOSED = 2
    readyState = 0
    withCredentials = false
    onopen: ((e: Event) => void) | null = null
    onmessage: ((e: MessageEvent) => void) | null = null
    onerror: ((e: Event) => void) | null = null
    url: string
    constructor(url: string) {
      super()
      this.url = String(url)
      instances.push(this)
    }
    close() {
      this.readyState = 2
    }
    emit(frame: unknown) {
      this.onmessage?.(new MessageEvent('message', { data: JSON.stringify(frame) }))
    }
  }
  ;(globalThis as { EventSource?: unknown }).EventSource = Stub
  return {
    instances,
    restore: () => {
      ;(globalThis as { EventSource?: unknown }).EventSource = original
    },
  }
}

/** Wait for a condition, in real time, up to `ms`. */
export async function waitFor(check: () => boolean, ms = 1000): Promise<void> {
  const deadline = Date.now() + ms
  while (Date.now() < deadline) {
    if (check()) return
    await new Promise((r) => setTimeout(r, 10))
  }
  if (check()) return
  throw new Error('waitFor: the condition never held')
}
