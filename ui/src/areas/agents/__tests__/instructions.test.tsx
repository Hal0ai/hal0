// @vitest-environment happy-dom
import { act } from 'react'
import { afterEach, describe, expect, test, vi } from 'vitest'
import { mount } from '../../../test/mount'
import { InstructionsBox } from '../InstructionsBox'

const settle = () => act(async () => { await new Promise((r) => setTimeout(r, 20)) })

function serve(texts: Record<string, string>) {
  const f = vi.fn(async (input: unknown, init?: { method?: string; body?: unknown }) => {
    const path = new URL(String(input), 'http://box.example').pathname
    const name = decodeURIComponent(path.split('/')[4] ?? '')
    const json = (b: unknown) => new Response(JSON.stringify(b), { status: 200, headers: { 'Content-Type': 'application/json' } })
    if (path.endsWith('/instructions')) return init?.method === 'PUT' ? json({ name, bytes: 4 }) : json({ name, text: texts[name] ?? '', cap_bytes: 40 })
    return json({})
  })
  vi.stubGlobal('fetch', f)
  return f
}
afterEach(() => vi.unstubAllGlobals())

const type = async (ta: HTMLTextAreaElement, value: string) => {
  await act(async () => {
    Object.getOwnPropertyDescriptor(HTMLTextAreaElement.prototype, 'value')?.set?.call(ta, value)
    ta.dispatchEvent(new Event('input', { bubbles: true }))
  })
}

describe('instructions box', () => {
  test('test_it_reads_and_saves_the_text_of_the_agent_it_is_given', async () => {
    const f = serve({ scout: 'Be brief.', hermes: 'Be kind.' })
    const m = mount(<InstructionsBox name="scout" />)
    await settle()
    const ta = document.querySelector('[data-testid="agent-instructions"] textarea') as HTMLTextAreaElement
    expect(ta.value).toBe('Be brief.')
    expect(document.body.textContent).toContain('a chat already open keeps the old text')
    await type(ta, 'Be terse.')
    const save = m.all('button').find((b) => b.textContent === 'Save instructions') as HTMLElement
    await act(async () => { save.dispatchEvent(new MouseEvent('click', { bubbles: true })) })
    await settle()
    const put = f.mock.calls.find((c) => c[1]?.method === 'PUT')
    expect(String(put?.[0])).toBe('/api/identity/agents/scout/instructions')
    expect(JSON.parse(String(put?.[1]?.body))).toEqual({ text: 'Be terse.' })
    expect(document.body.textContent).toContain('Instructions saved.')
    expect(f.mock.calls.some((c) => String(c[0]).includes('/personas'))).toBe(false)
    m.unmount()
  })

  test('test_text_over_the_cap_cannot_be_saved', async () => {
    serve({ scout: '' })
    const m = mount(<InstructionsBox name="scout" />)
    await settle()
    const ta = document.querySelector('[data-testid="agent-instructions"] textarea') as HTMLTextAreaElement
    await type(ta, 'x'.repeat(41))
    const save = m.all('button').find((b) => b.textContent === 'Save instructions') as HTMLButtonElement
    expect(save.disabled).toBe(true)
    expect(document.body.textContent).toContain('too long')
    m.unmount()
  })
})
