// @vitest-environment happy-dom
import { act } from 'react'
import { afterEach, describe, expect, test, vi } from 'vitest'
import { useToastStore } from '../../../ui/toastStore'
import { mount } from '../../../test/mount'
import { ImportProfile, exportProfile } from '../ProfilePortable'

const calls: { url: string; body: Record<string, unknown> | undefined }[] = []
const envelope = { kind: 'hal0.profile', schema_version: 1, name: 'fast', checksum: 'abc', profile: { flags: '-np 8' } }

function stub(over: { dry?: Record<string, unknown>; commit?: { status: number; body: unknown } } = {}) {
  calls.length = 0
  vi.stubGlobal('fetch', vi.fn(async (url: string, init?: RequestInit) => {
    const body = init?.body ? (JSON.parse(String(init.body)) as Record<string, unknown>) : undefined
    calls.push({ url: String(url), body })
    let r: { status: number; body: unknown } = { status: 200, body: envelope }
    if (String(url).endsWith('/import')) {
      r = body?.dry_run ? { status: 200, body: { valid: true, checksum_ok: true, name: 'fast', collides: false, ...over.dry } } : (over.commit ?? { status: 201, body: { name: 'fast' } })
    }
    return new Response(JSON.stringify(r.body), { status: r.status, headers: { 'content-type': 'application/json' } })
  }))
}
const button = (label: string): HTMLButtonElement => {
  const b = [...document.body.querySelectorAll('button')].find((x) => (x.textContent ?? '').trim() === label || x.getAttribute('aria-label') === label)
  if (!b) throw new Error(`no button "${label}"`)
  return b as HTMLButtonElement
}
const submitButton = (): HTMLButtonElement => [...document.body.querySelectorAll('button')].filter((b) => b.textContent === 'Import profile').pop() as HTMLButtonElement
const settle = () => act(async () => { await new Promise((r) => setTimeout(r, 30)) })
async function chooseFile() {
  const input = document.body.querySelector('input[type=file]') as HTMLInputElement
  const file = new File([JSON.stringify(envelope)], 'fast.hal0profile.json', { type: 'application/json' })
  Object.defineProperty(input, 'files', { value: [file], configurable: true })
  await act(async () => { input.dispatchEvent(new Event('change', { bubbles: true })) })
  await settle()
}

afterEach(() => {
  vi.unstubAllGlobals()
  document.body.innerHTML = ''
})

describe('profile export', () => {
  test('downloads the envelope the route answers', async () => {
    stub()
    const urls: Blob[] = []
    vi.stubGlobal('URL', Object.assign(URL, { createObjectURL: (b: Blob) => (urls.push(b), 'blob:x'), revokeObjectURL: () => undefined }))
    const click = vi.spyOn(HTMLAnchorElement.prototype, 'click').mockImplementation(() => undefined)
    await exportProfile('fast')
    expect(calls[0].url).toBe('/api/profiles/fast/export')
    expect(JSON.parse(await urls[0].text())).toMatchObject({ name: 'fast' })
    expect(click).toHaveBeenCalled()
  })

  test('says so when the route refuses', async () => {
    vi.stubGlobal('fetch', vi.fn(async () => new Response(JSON.stringify({ error: { code: 'profiles.not_found', message: 'No such profile' } }), { status: 404, headers: { 'content-type': 'application/json' } })))
    await exportProfile('gone')
    await settle()
    expect(useToastStore.getState().items.map((t) => t.text)).toContain('No such profile')
  })
})

describe('profile import', () => {
  test('checks the file, then imports it under the name', async () => {
    stub()
    mount(<ImportProfile />)
    await act(async () => button('Import profile').click())
    await chooseFile()
    expect(calls[0].body).toMatchObject({ dry_run: true, envelope })
    await act(async () => submitButton().click())
    await settle()
    expect(calls[1].body).toMatchObject({ name: 'fast', force: false, envelope })
  })

  test('will not replace an existing profile until it is allowed', async () => {
    stub({ dry: { collides: true } })
    mount(<ImportProfile />)
    await act(async () => button('Import profile').click())
    await chooseFile()
    expect(submitButton().disabled).toBe(true)
  })

  test('shows the route error', async () => {
    stub({ commit: { status: 400, body: { error: { code: 'profiles.checksum_mismatch', message: 'Checksum does not match' } } } })
    mount(<ImportProfile />)
    await act(async () => button('Import profile').click())
    await chooseFile()
    await act(async () => submitButton().click())
    await settle()
    expect(document.body.textContent).toContain('Checksum does not match')
  })

  test('says why Import is disabled on a name clash, and labels the switch', async () => {
    stub({ dry: { collides: true, runner: 'standard', runtime_family: 'llama-server' } })
    mount(<ImportProfile />)
    await act(async () => button('Import profile').click())
    await chooseFile()
    const text = document.body.textContent ?? ''
    expect(text).toContain('A profile named fast already exists. Pick another name, or turn on Replace.')
    expect(text).toContain('Replace the profile that already has this name.')
    expect(document.body.querySelector('[aria-label="Replace existing"]')).not.toBeNull()
    expect(text).toContain('standard')
    expect(submitButton().disabled).toBe(true)
  })

  test('shows what will be created and warns about a missing runtime', async () => {
    stub({ dry: { runner_stripped: true } })
    mount(<ImportProfile />)
    await act(async () => button('Import profile').click())
    await chooseFile()
    const text = document.body.textContent ?? ''
    expect(text).toContain('New profile')
    expect(text).toContain('None set')
    expect(text).toContain('No runtime like it here')
    expect(text).not.toContain('already exists')
  })
})
