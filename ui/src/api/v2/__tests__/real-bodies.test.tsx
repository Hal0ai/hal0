// @vitest-environment happy-dom
// Every body the UI sends is one the real route takes. real-bodies.json is written by
// tests/ui_contracts/test_v2_bodies.py from the route models.
import { act } from 'react'
import { afterEach, describe, expect, test, vi } from 'vitest'
import { mount } from '../../../test/mount'
import { bodyProblems, bodyRow } from '../../../mocks/v2/bodies'
import { mockState, resolveMock } from '../../../mocks/v2/handlers'
import { useSaveProject, useCreateProject } from '../../../areas/chat/projects'
import { useCreateAgent, usePatchAgentGrants, usePatchGrants } from '../agents'
import { useStartRun, useSteerRun } from '../runs'
import type { Grants } from '../types'

afterEach(() => vi.unstubAllGlobals())

const grants: Grants = { slots: ['agent'], default_slot: 'agent', shared: 'read', private_read: true, private_write: true, tools: [], may_run: [] }

/** Run one hook's mutation against a recording fetch; give back what went on the wire. */
async function wire(use: () => { run(b: never): Promise<unknown> }, body: unknown): Promise<{ method: string; path: string; sent: unknown }> {
  const fetchMock = vi.fn().mockResolvedValue(new Response('{}', { status: 200, headers: { 'Content-Type': 'application/json' } }))
  vi.stubGlobal('fetch', fetchMock)
  let run!: (b: never) => Promise<unknown>
  const Probe = () => {
    run = use().run
    return null
  }
  const m = mount(<Probe />)
  await act(async () => {
    await run(body as never)
  })
  m.unmount()
  const [url, init] = fetchMock.mock.calls[0] as [string, RequestInit]
  return { method: String(init.method), path: new URL(url, 'http://box.example').pathname, sent: init.body ? JSON.parse(String(init.body)) : undefined }
}

const cases: [string, () => { run(b: never): Promise<unknown> }, unknown][] = [
  ['create agent', useCreateAgent as never, { name: 'scout', kind: 'headless' }],
  ['patch grants (agents page)', (() => usePatchGrants('scout')) as never, grants],
  ['patch grants (chat page)', usePatchAgentGrants as never, { name: 'scout', grants }],
  ['start run', useStartRun as never, { agent: 'scout', task: 'look', writes: false }],
  ['steer run', (() => useSteerRun('run-1')) as never, { text: 'hello' }],
  ['register project', useCreateProject as never, { path: '/srv/proj' }],
  ['save project policy', useSaveProject as never, { slug: 'proj', merge_mode: 'manual', test_command: null, network_lockdown: true }],
]

describe('bodies the UI sends', () => {
  test.each(cases)('test_%s_body_is_one_the_route_takes', async (_name, use, body) => {
    const { method, path, sent } = await wire(use, body)
    expect(bodyRow(method, path), `${method} ${path} has no row in real-bodies.json`).toBeDefined()
    expect(bodyProblems(method, path, sent)).toEqual([])
  })
})

describe('mocks refuse what the route refuses', () => {
  test('test_unknown_field_is_422', () => {
    const r = resolveMock('PATCH', '/api/identity/agents/scout/grants', { name: 'scout', grants }, mockState())
    expect(r?.status).toBe(422)
  })
  test('test_missing_required_field_is_422', () => {
    expect(bodyProblems('POST', '/api/runs', { agent: 'scout' })).toEqual(['StartBody.task: required'])
  })
  test('test_a_route_without_a_model_takes_any_object', () => {
    expect(bodyProblems('POST', '/api/runs/run-1/stop', {})).toEqual([])
  })
})
