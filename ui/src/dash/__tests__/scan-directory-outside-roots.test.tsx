// @vitest-environment happy-dom
//
// ScanDirectoryModal (#4262). The scan preview examines only paths under a
// model root and lists any other path under `skipped` with the reason
// `outside_model_roots`. The modal says so, naming the path and where the scan
// dirs are set, instead of showing an empty result.
//
// model-modals.jsx is a window-globals dash module, so the primitives are
// installed before the dynamic import. The hooks it calls are faked.
import React, { act } from 'react'
import * as ReactDOMClient from 'react-dom/client'
import { createPortal } from 'react-dom'
import { createRoot } from 'react-dom/client'
import { afterEach, describe, expect, it, vi } from 'vitest'

;(globalThis as unknown as { IS_REACT_ACT_ENVIRONMENT: boolean }).IS_REACT_ACT_ENVIRONMENT = true
;(globalThis as unknown as { window: typeof globalThis }).window = globalThis
;(globalThis as unknown as { React: typeof React }).React = React
;(globalThis as unknown as { ReactDOM: unknown }).ReactDOM = { ...ReactDOMClient, createPortal }
;(globalThis as unknown as { Icons: unknown }).Icons = new Proxy({}, { get: () => null })

// Stable objects: the modal re-seeds its form whenever the settings object changes.
const { previewBox, settings, models } = vi.hoisted(() => ({
  previewBox: { data: undefined as unknown },
  settings: { data: { models: { roots: ['/mnt/ai-models'] } } },
  models: { data: [] },
}))

const idle = () => ({ reset: vi.fn(), mutateAsync: vi.fn(), isPending: false, isError: false })

vi.mock('@/api/hooks/useModels', async () => {
  const actual = await vi.importActual<typeof import('@/api/hooks/useModels')>('@/api/hooks/useModels')
  return {
    ...actual,
    useModels: () => models,
    useScanPreview: () => ({ ...idle(), data: previewBox.data }),
    useAddModelFromPath: () => idle(),
  }
})

vi.mock('@/api/hooks/useSettings', () => ({
  useSettings: () => settings,
}))

await import('../primitives.jsx')
await import('../model-modals.jsx')
const ScanDirectoryModal = (
  globalThis as unknown as { ScanDirectoryModal: React.ComponentType<{ open: boolean; onClose: () => void }> }
).ScanDirectoryModal

let host: HTMLDivElement | null = null

function render(): HTMLElement {
  host = document.createElement('div')
  document.body.appendChild(host)
  const root = createRoot(host)
  act(() => root.render(<ScanDirectoryModal open onClose={() => {}} />))
  return document.body
}

afterEach(() => {
  host?.remove()
  host = null
  document.body.innerHTML = ''
})

describe('ScanDirectoryModal: a path outside every model root', () => {
  it('names the path that was not scanned and where the scan dirs are set', () => {
    previewBox.data = {
      preview: [],
      count: 0,
      skipped: [{ path: '/home/someone/Downloads', reason: 'outside_model_roots' }],
    }
    const note = render().querySelector('[data-testid="scan-outside-roots"]')
    expect(note).not.toBeNull()
    expect(note!.textContent).toContain('/home/someone/Downloads')
    expect(note!.textContent).toContain('[models].roots')
    expect(note!.textContent).toContain('Settings → Storage')
  })

  it('shows no such note for other skipped reasons', () => {
    previewBox.data = {
      preview: [],
      count: 0,
      skipped: [{ path: '/mnt/ai-models/d.gguf', reason: 'drafter_without_target' }],
    }
    expect(render().querySelector('[data-testid="scan-outside-roots"]')).toBeNull()
  })
})
