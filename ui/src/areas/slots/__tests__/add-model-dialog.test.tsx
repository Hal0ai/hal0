// @vitest-environment happy-dom
import { act } from 'react'
import { beforeEach, describe, expect, test, vi } from 'vitest'
import { mount } from '../../../test/mount'
import { AddModelDialog } from '../AddModelDialog'

const GB = 1024 ** 3
const calls: { path: string; body: unknown }[] = []
let replies: Record<string, unknown> = {}

vi.mock('../../../api/client', async (orig) => ({
  ...(await orig<typeof import('../../../api/client')>()),
  api: vi.fn(async (path: string, opts?: { body?: unknown }) => {
    calls.push({ path, body: opts?.body })
    const key = Object.keys(replies).find((k) => path.startsWith(k))
    const r = key ? replies[key] : {}
    if (r instanceof Error) throw r
    return r
  }),
}))
vi.mock('../../../api/v2', async (orig) => ({
  ...(await orig<typeof import('../../../api/v2')>()),
  useAreaQuery: (_key: unknown, path: string) => ({ status: 'ok', data: path === '/api/chat-templates' ? [{ id: 'auto', label: 'Auto' }, { id: 'chatml', label: 'chatml', valid: true }] : path === '/api/models/pulls' ? [] : { disk_free_mb: 100 * 1024 } }),
}))

const q = (sel: string) => document.body.querySelector<HTMLElement>(sel)
const buttons = () => [...document.body.querySelectorAll<HTMLButtonElement>('.u-modal button')]
const button = (label: string) => {
  const b = buttons().find((x) => (x.textContent ?? '').trim().startsWith(label))
  if (!b) throw new Error(`no button ${label}`)
  return b
}
const click = (el: HTMLElement) => act(async () => { el.dispatchEvent(new MouseEvent('click', { bubbles: true, cancelable: true })) })
const type = (el: HTMLInputElement, v: string) =>
  act(async () => {
    Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value')?.set?.call(el, v)
    el.dispatchEvent(new Event('input', { bubbles: true }))
  })

const dialog = (over: Partial<Parameters<typeof AddModelDialog>[0]> = {}) => mount(<AddModelDialog catalog={[]} freeBytes={32 * GB} onClose={() => undefined} onChanged={() => undefined} {...over} />)

beforeEach(() => {
  calls.length = 0
  replies = {}
})

describe('add a model dialog', () => {
  test('a disabled primary says why in visible text', () => {
    const m = dialog()
    expect(button('Scan').disabled).toBe(true)
    expect(q('.slots-why')?.textContent).toMatch(/folder path/i)
    m.unmount()
  })

  test('a scan that found nothing says so', async () => {
    replies = { '/api/models/scan/preview': { preview: [], skipped: [] } }
    const m = dialog()
    await type(q('.u-modal input[type=text], .u-modal input:not([type])') as HTMLInputElement, '/models/empty')
    await click(button('Scan'))
    expect(q('.u-modal')?.textContent).toContain('No models were found')
    m.unmount()
  })

  test('files it could not identify are set apart and not added', async () => {
    replies = {
      '/api/models/scan/preview': {
        preview: [
          { path: '/models/a.gguf', kind: 'gguf', suggested_name: 'a', size_bytes: GB, raw_hints: { quant: 'Q4_K_M' } },
          { path: '/models/x.bin', kind: 'unknown', size_bytes: 3 },
        ],
        skipped: [],
      },
    }
    const m = dialog()
    await type(q('.u-modal input:not([type])') as HTMLInputElement, '/models')
    await click(button('Scan'))
    expect(document.body.querySelectorAll('[data-testid=scan-row]')).toHaveLength(1)
    expect(q('[data-testid=scan-unknown]')?.textContent).toContain('/models/x.bin')
    m.unmount()
  })

  test('a model already on the box is marked, unchecked and not selectable; a hash name reads as the file stem', async () => {
    const hash = 'a'.repeat(64)
    replies = {
      '/api/models/scan/preview': {
        preview: [
          { path: '/models/have.gguf', kind: 'gguf', suggested_name: 'have', size_bytes: GB },
          { path: `/models/snap/Qwen3-4B-Q4_K_M.gguf`, resolved_path: `/models/blobs/${hash}`, kind: 'gguf', suggested_name: hash, size_bytes: GB },
        ],
        skipped: [],
      },
    }
    const m = dialog({ known: ['have'] })
    await type(q('.u-modal input:not([type])') as HTMLInputElement, '/models')
    await click(button('Scan'))
    const rows = [...document.body.querySelectorAll<HTMLElement>('[data-testid=scan-row]')]
    const boxes = rows.map((r) => r.querySelector('input') as HTMLInputElement)
    expect(boxes.map((b) => [b.checked, b.disabled])).toEqual([[false, true], [true, false]])
    expect(rows[0].textContent).toContain('Already added')
    expect(rows[1].textContent).toContain('Qwen3-4B-Q4_K_M')
    expect(rows[1].textContent).not.toContain(hash)
    expect(rows[1].querySelector('.slots-add-name')?.getAttribute('title')).toBe(hash)
    m.unmount()
  })

  test('the three ways are tabs: a tablist, role=tab and aria-selected on the current one', () => {
    const m = dialog()
    expect(q('[role=tablist]')).not.toBeNull()
    const tabs = [...document.body.querySelectorAll('[role=tab]')]
    expect(tabs.map((t) => t.getAttribute('aria-selected'))).toEqual(['true', 'false', 'false'])
    expect(tabs.some((t) => t.hasAttribute('aria-pressed'))).toBe(false)
    m.unmount()
  })

  test('Hugging Face results are rows with the downloads and a Select action', async () => {
    replies = { '/api/hf/search': { results: [{ id: 'acme/tiny-GGUF', downloads: 12345, gated: false }, { id: 'acme/locked', downloads: 0, gated: true }] } }
    const m = dialog({ way: 'hf' })
    await type(q('.u-modal input:not([type])') as HTMLInputElement, 'tiny')
    await click(button('Look up'))
    const rows = [...document.body.querySelectorAll<HTMLElement>('[data-testid=hf-hit]')]
    expect(rows).toHaveLength(2)
    expect(rows[0].textContent).toContain('acme/tiny-GGUF')
    expect(rows[0].textContent).toContain('12.3K downloads')
    expect(rows[1].textContent).toContain('Gated')
    expect(rows[0].querySelector('button')?.textContent).toBe('Select')
    m.unmount()
  })

  test('the catalog preselects nothing and Pull stays off with a visible reason until a model is chosen', async () => {
    const row = { id: 'big', name: 'Big model', source: 'catalog', bytes: 49 * GB, ctx: null, vision: false, jobs: [], slots: [], loaded: [], update: false, onBox: false, repo: 'acme/big-GGUF', pull: null } as never
    replies = { '/api/models/inspect': { variants: [{ id: 'big-Q4_K_M.gguf', quant: 'Q4_K_M', size_bytes: 5 * GB, complete: true }], mmproj: [], drafts: [] } }
    const m = dialog({ way: 'catalog', catalog: [row] })
    const sel = q('.u-modal select') as HTMLSelectElement
    expect(sel.value).toBe('')
    expect(sel.textContent).toContain('Big model · ')
    expect(calls.filter((c) => c.path === '/api/models/inspect')).toHaveLength(0)
    expect(button('Pull').disabled).toBe(true)
    expect(q('.slots-why')?.textContent).toMatch(/choose a model/i)
    m.unmount()
  })

  test('a partly failed commit keeps the refused file selected and says so', async () => {
    replies = {
      '/api/models/scan/preview': { preview: [{ path: '/models/a.gguf', kind: 'gguf', suggested_name: 'a', size_bytes: GB }, { path: '/models/b.gguf', kind: 'gguf', suggested_name: 'b', size_bytes: GB }], skipped: [] },
      '/api/models/scan': { added: ['a'], skipped: [{ path: '/models/b.gguf', reason: 'models.already_exists' }] },
    }
    const m = dialog()
    await type(q('.u-modal input:not([type])') as HTMLInputElement, '/models')
    await click(button('Scan'))
    await click(button('Add selected'))
    expect(q('.u-modal')?.textContent).toContain('Some models were not added')
    const rows = [...document.body.querySelectorAll<HTMLInputElement>('[data-testid=scan-row] input')]
    expect(rows).toHaveLength(1)
    expect(rows[0].checked).toBe(true)
    m.unmount()
  })

  test('the quantisation list marks the suggestion and shows its reason', async () => {
    replies = {
      '/api/models/inspect': { variants: [{ id: 'm-Q8_0.gguf', quant: 'Q8_0', size_bytes: 8 * GB, complete: true }, { id: 'm-Q4_K_M.gguf', quant: 'Q4_K_M', size_bytes: 5 * GB, complete: true }], mmproj: [], drafts: [] },
      '/api/models/suggest-quant': { quant: 'Q4_K_M', fits_now: true, reason: 'Q4_K_M takes about 15% of this box' },
    }
    const m = dialog({ way: 'hf', repo: 'o/m-GGUF' })
    await act(async () => { await Promise.resolve() })
    await act(async () => { await Promise.resolve() })
    expect(q('[data-testid=suggest-reason]')?.textContent).toContain('15%')
    const rows = [...document.body.querySelectorAll('[data-testid=quant-row]')]
    expect(rows).toHaveLength(2)
    expect(rows[1].textContent).toContain('Suggested')
    expect((rows[1].querySelector('input') as HTMLInputElement).checked).toBe(true)
    m.unmount()
  })

  test('each quantisation says how it fits the free memory, with the numbers', async () => {
    replies = {
      '/api/models/inspect': { variants: [{ id: 'm-Q8_0.gguf', quant: 'Q8_0', size_bytes: 40 * GB, complete: true }, { id: 'm-Q4_K_M.gguf', quant: 'Q4_K_M', size_bytes: 5 * GB, complete: true }], mmproj: [], drafts: [] },
      '/api/models/suggest-quant': { quant: 'Q4_K_M', fits_now: true, reason: '' },
    }
    const m = dialog({ way: 'hf', repo: 'o/m-GGUF' })
    await act(async () => { await Promise.resolve() })
    await act(async () => { await Promise.resolve() })
    const rows = [...document.body.querySelectorAll<HTMLElement>('[data-testid=quant-row]')]
    expect(rows[0].querySelector('[data-tip]')?.getAttribute('data-tip')).toBe('○ ≈ 40 GB needed · exceeds 32 GB free — will likely fail to load. Saves anyway; the slot will report the failure.')
    expect(rows[1].querySelector('[data-tip]')?.getAttribute('data-tip')).toBe('✓ model + ceiling ≈ 5 GB · 32 GB GTT free — fits')
    expect(q('[data-testid=quant-fit]')?.textContent).toBe('✓ model + ceiling ≈ 5 GB · 32 GB GTT free — fits')
    m.unmount()
  })

  test('a chat template can be pinned at pull time; auto sends none', async () => {
    replies = {
      '/api/models/inspect': { variants: [{ id: 'm-Q4_K_M.gguf', quant: 'Q4_K_M', size_bytes: 5 * GB, complete: true }], mmproj: [], drafts: [] },
      '/api/models/suggest-quant': { quant: 'Q4_K_M', fits_now: true, reason: '' },
      '/api/models/m-q4-k-m/pull': {},
    }
    const m = dialog({ way: 'hf', repo: 'o/m-GGUF' })
    await act(async () => { await Promise.resolve() })
    await act(async () => { await Promise.resolve() })
    const sel = document.body.querySelector<HTMLSelectElement>('.u-modal select[aria-label="Chat template"]') as HTMLSelectElement
    expect([...sel.options].map((o) => o.value)).toEqual(['auto', 'chatml'])
    await click(button('Pull'))
    const first = calls.find((c) => c.path.endsWith('/pull'))
    expect(first?.body).toEqual({ hf_repo: 'o/m-GGUF', hf_filename: 'm-Q4_K_M.gguf' })
    m.unmount()
  })

  test('a pinned chat template rides the pull body', async () => {
    replies = {
      '/api/models/inspect': { variants: [{ id: 'm-Q4_K_M.gguf', quant: 'Q4_K_M', size_bytes: 5 * GB, complete: true }], mmproj: [], drafts: [] },
      '/api/models/suggest-quant': { quant: 'Q4_K_M', fits_now: true, reason: '' },
      '/api/models/m-q4-k-m/pull': {},
    }
    const m = dialog({ way: 'hf', repo: 'o/m-GGUF' })
    await act(async () => { await Promise.resolve() })
    await act(async () => { await Promise.resolve() })
    const sel = document.body.querySelector<HTMLSelectElement>('.u-modal select[aria-label="Chat template"]') as HTMLSelectElement
    await act(async () => {
      Object.getOwnPropertyDescriptor(HTMLSelectElement.prototype, 'value')?.set?.call(sel, 'chatml')
      sel.dispatchEvent(new Event('change', { bubbles: true }))
    })
    await click(button('Pull'))
    expect(calls.find((c) => c.path.endsWith('/pull'))?.body).toMatchObject({ chat_template: 'chatml' })
    m.unmount()
  })

  test('a draft model that does not fit shows the drafter reason', async () => {
    replies = {
      // The mock matches by prefix, so the longer path goes first.
      '/api/models/inspect-draft': { fit: { ok: false, reasons: ['hidden size 4096 differs from 5120'] } },
      '/api/models/inspect': { variants: [{ id: 'm-Q4_K_M.gguf', quant: 'Q4_K_M', size_bytes: 5 * GB, complete: true }], mmproj: [], drafts: [{ id: 'd.gguf', repo: 'o/d', size_bytes: GB }] },
      '/api/models/suggest-quant': { quant: 'Q4_K_M', fits_now: true, reason: '' },
    }
    const m = dialog({ way: 'hf', repo: 'o/m-GGUF' })
    await act(async () => { await Promise.resolve() })
    await act(async () => { await Promise.resolve() })
    const sel = document.body.querySelector<HTMLSelectElement>('.u-modal select[aria-label="Draft model"]') as HTMLSelectElement
    await act(async () => {
      Object.getOwnPropertyDescriptor(HTMLSelectElement.prototype, 'value')?.set?.call(sel, 'd.gguf')
      sel.dispatchEvent(new Event('change', { bubbles: true }))
    })
    await act(async () => { await Promise.resolve() })
    expect(q('.u-modal')?.textContent).toContain('hidden size 4096 differs from 5120')
    expect(button('Pull').disabled).toBe(true)
    m.unmount()
  })

  test('a download that does not fit the disk is refused with the reason in text', async () => {
    replies = {
      '/api/models/inspect': { variants: [{ id: 'm-Q8_0.gguf', quant: 'Q8_0', size_bytes: 400 * GB, complete: true }], mmproj: [], drafts: [] },
      '/api/models/suggest-quant': { quant: 'Q8_0', fits_now: false, reason: 'nothing fits' },
    }
    const m = dialog({ way: 'hf', repo: 'o/m-GGUF' })
    await act(async () => { await Promise.resolve() })
    await act(async () => { await Promise.resolve() })
    expect(button('Pull').disabled).toBe(true)
    expect(q('.slots-why')?.textContent).toMatch(/not enough free disk/i)
    m.unmount()
  })
})
