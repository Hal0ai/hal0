// @vitest-environment happy-dom
//
// Stacks — Load dialog and pinned slots (#4198). An apply keeps pinned slots
// running unless the operator asks to replace the whole line-up; the dialog
// must name the pinned slots it keeps and offer that choice, off by default.
import React from 'react'
import { renderToStaticMarkup } from 'react-dom/server'
import { describe, expect, it } from 'vitest'

;(globalThis as unknown as { React: typeof React }).React = React
;(globalThis as unknown as { Icons: unknown }).Icons = new Proxy({}, { get: () => null })

import {
  previewFromDryRun,
  LoadDialog,
  loadResultToast,
  applyRequest,
} from '../stacks.jsx'
import { stackApplyUrl } from '../../api/hooks/useStacks'

const VM = {
  slug: 'coding',
  name: 'Coding',
  intent: 'two-slot coding stack',
  slots: [{ name: 'agent2', model: 'qwen3-coder', available: true }],
}
const noop = () => {}
function render(preview: unknown, unloadPinned = false) {
  return renderToStaticMarkup(
    <LoadDialog
      vm={VM} preview={preview} busy={false} unloadPinned={unloadPinned}
      onUnloadPinnedChange={noop} onLoad={noop} onPull={noop} onClose={noop}
    />,
  )
}
const KEPT = {
  status: 'ok', unloads: ['img'], creates: [], warnings: [],
  keptPinned: ['agent', 'memory-extract'], pinned: ['agent', 'memory-extract'],
}

describe('previewFromDryRun pinned fields', () => {
  it('carries kept_pinned and pinned', () => {
    const p: any = previewFromDryRun({ unloads: ['img'], kept_pinned: ['agent'], pinned: ['agent', 'memory'] })
    expect(p.keptPinned).toEqual(['agent'])
    expect(p.pinned).toEqual(['agent', 'memory'])
  })
  it('keeps empty lists as empty lists', () => {
    const p: any = previewFromDryRun({ unloads: [], kept_pinned: [], pinned: [] })
    expect(p.keptPinned).toEqual([])
    expect(p.pinned).toEqual([])
  })
  it('leaves absent fields (older API) off the preview', () => {
    const p: any = previewFromDryRun({ unloads: [] })
    expect(p.status).toBe('ok')
    expect('pinned' in p).toBe(false)
    expect('keptPinned' in p).toBe(false)
  })
  it('still fails without an unloads array', () => {
    expect(previewFromDryRun({ pinned: ['a'] })).toEqual({ status: 'error' })
  })
})

describe('LoadDialog pinned section', () => {
  it('shows nothing when no pinned slot is kept', () => {
    const html = render({ ...KEPT, keptPinned: [], pinned: [] })
    expect(html).not.toContain('st-load-kept-pinned')
    expect(html).not.toContain('st-load-unload-pinned')
  })
  it('names the kept slots and offers an unticked checkbox', () => {
    const html = render(KEPT)
    expect(html).toContain('st-load-kept-pinned')
    expect(html).toContain('Pinned slots that stay running')
    expect(html).toContain('agent, memory-extract')
    expect(html).toContain('st-load-unload-pinned')
    expect(html).toContain('Also unload pinned slots (replace the whole line-up)')
    expect(html).not.toMatch(/st-load-unload-pinned[^>]*checked/)
    expect(html).not.toMatch(/checked[^>]*st-load-unload-pinned/)
  })
  it('older API: neither section nor checkbox', () => {
    const html = render({ status: 'ok', unloads: [], creates: [], warnings: [], })
    expect(html).not.toContain('st-load-kept-pinned')
    expect(html).not.toContain('st-load-unload-pinned')
  })
  it('failed or loading preview: neither', () => {
    for (const p of [{ status: 'error' }, { status: 'loading' }, null]) {
      const html = render(p)
      expect(html).not.toContain('st-load-kept-pinned')
      expect(html).not.toContain('st-load-unload-pinned')
    }
  })
  it('ticked: checked, names the pinned slots to unload, kept section gone', () => {
    const html = render({ ...KEPT, keptPinned: [], unloads: ['img', 'agent', 'memory-extract'] }, true)
    expect(html).toContain('st-load-unload-pinned')
    expect(html).toMatch(/checked/)
    expect(html).toContain('st-load-unload-pinned-note')
    expect(html).toContain('Pinned slots that will also be unloaded: agent, memory-extract')
    expect(html).not.toContain('st-load-kept-pinned')
  })
  it('ticked: pinned names appear once, in the pinned note, not in the unloads list', () => {
    const html = render({ ...KEPT, keptPinned: [], unloads: ['img', 'agent', 'memory-extract'] }, true)
    expect(html).toContain('1 running slot not in this stack will be unloaded: img.')
    expect(html.match(/memory-extract/g)?.length).toBe(1)
  })
  it('ticked with only pinned slots to unload: the unloads list does not say none go', () => {
    const html = render({ ...KEPT, keptPinned: [], unloads: ['agent', 'memory-extract'] }, true)
    expect(html).not.toContain('No other running slots will be unloaded.')
    expect(html).toContain('No unpinned running slots will be unloaded.')
    expect(html.match(/memory-extract/g)?.length).toBe(1)
  })
  it('a box that cannot converge (all three lists empty) shows no pinned section', () => {
    const html = render(previewFromDryRun({ unloads: [], kept_pinned: [], pinned: [] }))
    expect(html).not.toContain('st-load-pinned')
    expect(html).not.toContain('st-load-unload-pinned')
    expect(html).toContain('No other running slots will be unloaded.')
  })
})

describe('stackApplyUrl', () => {
  it('adds unload_pinned only when asked', () => {
    expect(stackApplyUrl('coding', { dryRun: true })).toBe('/api/stacks/coding/apply?dry_run=true')
    expect(stackApplyUrl('coding', { dryRun: true, unloadPinned: true })).toBe(
      '/api/stacks/coding/apply?dry_run=true&unload_pinned=true')
    expect(stackApplyUrl('coding', { dryRun: false })).toBe('/api/stacks/coding/apply')
    expect(stackApplyUrl('coding', { dryRun: false, unloadPinned: true })).toBe(
      '/api/stacks/coding/apply?unload_pinned=true')
    expect(stackApplyUrl('coding', { dryRun: false, unloadPinned: false })).toBe('/api/stacks/coding/apply')
  })
})

describe('applyRequest', () => {
  it('passes the choice through to the commit', () => {
    expect(applyRequest(VM, true)).toEqual({ slug: 'coding', dryRun: false, unloadPinned: true })
    expect(applyRequest(VM, false)).toEqual({ slug: 'coding', dryRun: false, unloadPinned: false })
  })
})

describe('loadResultToast kept pinned', () => {
  it('mentions kept pinned slots', () => {
    const [msg] = loadResultToast('Coding', { converged: { unloaded: [], kept_pinned: ['agent'], errors: [] } })
    expect(msg).toContain('kept pinned: agent')
  })
  it('is silent when none were kept', () => {
    const [msg] = loadResultToast('Coding', { converged: { unloaded: [], kept_pinned: [], errors: [] } })
    expect(msg).not.toContain('pinned')
  })
})
