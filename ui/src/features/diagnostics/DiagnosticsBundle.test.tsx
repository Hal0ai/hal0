// @vitest-environment happy-dom
import { act } from 'react'
import { afterEach, expect, test, vi } from 'vitest'
import { mount } from '../../test/mount'
import { DiagnosticsBundle } from './DiagnosticsBundle'

const settle = () => act(async () => { await new Promise((r) => setTimeout(r, 20)) })
const button = (m: ReturnType<typeof mount>) => m.all('button').find((b) => b.textContent?.includes('Download')) as HTMLButtonElement

afterEach(() => {
  vi.unstubAllGlobals()
  vi.restoreAllMocks()
  document.body.innerHTML = ''
})

function stub(reply: () => Response | Promise<Response>) {
  const bodies: unknown[] = []
  vi.stubGlobal('fetch', vi.fn(async (_url: string, init?: RequestInit) => {
    bodies.push(JSON.parse(String(init?.body)))
    return reply()
  }))
  const saved: string[] = []
  vi.spyOn(URL, 'createObjectURL').mockReturnValue('blob:x')
  vi.spyOn(URL, 'revokeObjectURL').mockImplementation(() => {})
  vi.spyOn(HTMLAnchorElement.prototype, 'click').mockImplementation(function (this: HTMLAnchorElement) { saved.push(this.download) })
  return { bodies, saved }
}

const zip = () => new Response('PK', { headers: { 'Content-Disposition': 'attachment; filename="hal0-diagnostics-1.zip"' } })

test('logs are off until asked for, and the server names the file', async () => {
  const { bodies, saved } = stub(zip)
  const m = mount(<DiagnosticsBundle />)
  await act(async () => button(m).click())
  await settle()
  await act(async () => (m.all('[role="switch"]')[0] as HTMLElement).click())
  await act(async () => button(m).click())
  await settle()
  expect(bodies).toEqual([{ logs: false }, { logs: true }])
  expect(saved).toEqual(['hal0-diagnostics-1.zip', 'hal0-diagnostics-1.zip'])
  m.unmount()
})

test('a refusal is shown and nothing is saved', async () => {
  const { saved } = stub(() => new Response(JSON.stringify({ error: { code: 'doctor.bundle_busy', message: 'already being built' } }), { status: 409 }))
  const m = mount(<DiagnosticsBundle />)
  await act(async () => button(m).click())
  await settle()
  expect(document.body.textContent).toContain('already being built')
  expect(saved).toEqual([])
  m.unmount()
})

test('a second click while it builds sends nothing', async () => {
  let done!: (r: Response) => void
  const { bodies } = stub(() => new Promise<Response>((r) => { done = r }))
  const m = mount(<DiagnosticsBundle />)
  await act(async () => { button(m).click(); button(m).click() })
  expect(bodies).toHaveLength(1)
  await act(async () => done(zip()))
  await settle()
  m.unmount()
})
