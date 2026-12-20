// @vitest-environment happy-dom
// Every body the UI sends is one the real route takes. real-bodies.json is written by
// tests/ui_contracts/test_v2_bodies.py from the route models.
import { act } from 'react'
import { afterEach, describe, expect, test, vi } from 'vitest'
import { mount } from '../../../test/mount'
import { bodyProblems, bodyRow } from '../../../mocks/v2/bodies'
import bodies from '../real-bodies.json'
import { mockState, resolveMock } from '../../../mocks/v2/handlers'
import { useSaveProject, useCreateProject } from '../../../areas/chat/projects'
import { useCreateAgent, useCreateHermesProfile, usePatchAgentGrants, usePatchGrants } from '../agents'
import { useDeleteMemory } from '../memory'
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
  ['create hermes profile', useCreateHermesProfile as never, { name: 'scout', slot: 'agent' }],
  ['patch grants (agents page)', (() => usePatchGrants('scout')) as never, grants],
  ['patch grants (chat page)', usePatchAgentGrants as never, { name: 'scout', grants }],
  ['start run', useStartRun as never, { agent: 'scout', task: 'look', writes: false }],
  ['steer run', (() => useSteerRun('run-1')) as never, { text: 'hello' }],
  ['register project', useCreateProject as never, { path: '/srv/proj' }],
  ['save project policy', useSaveProject as never, { slug: 'proj', merge_mode: 'manual', test_command: null, network_lockdown: true }],
  ['delete memory', useDeleteMemory as never, { bank: 'hal0:shared', id: 'mem-1' }],
]

// Bodies built inline at a call site, with no hook to record from. Each is the literal the named
// file sends; change the call site and this row together.
const inline: [string, string, string, unknown][] = [
  ['create install (api/v2/agents.ts)', 'POST', '/api/identity/agents/scout/installs', { label: 'laptop', memory_mode: 'hooks' }],
  ['save memory (api/v2/memory.ts)', 'POST', '/api/memory2/save', { text: 'a fact', private: false }],
  ['decide approval (RunsTab, RunSlot)', 'POST', '/api/runs/approvals/ap-1', { choice: 'approve' }],
  ['merge run (api/v2/projects.ts)', 'POST', '/api/projects/proj/runs/run-1/merge', { target: 'main' }],
  ['undo merge (api/v2/projects.ts)', 'POST', '/api/projects/proj/undo', { undo_tag: 'hal0/undo-1' }],
]

// Routes with a body model that the UI does not call. A row here needs its reason.
const notCalled = new Set(['POST /api/memory2/recall']) // recall is an agent tool; the dashboard searches through the bank routes

const covered = new Set<string>()
const keyOf = (method: string, path: string) => {
  const row = bodyRow(method, path)
  return row ? `${row.method} ${row.path}` : ''
}

describe('bodies the UI sends', () => {
  test.each(inline)('test_%s_body_is_one_the_route_takes', (_name, method, path, body) => {
    covered.add(keyOf(method, path))
    expect(bodyProblems(method, path, body)).toEqual([])
  })
  test.each(cases)('test_%s_body_is_one_the_route_takes', async (_name, use, body) => {
    const { method, path, sent } = await wire(use, body)
    covered.add(keyOf(method, path))
    expect(bodyRow(method, path), `${method} ${path} has no row in real-bodies.json`).toBeDefined()
    expect(bodyProblems(method, path, sent)).toEqual([])
  })
})

describe('every route with a body model is checked', () => {
  test('test_no_modelled_route_lacks_a_sample_body', () => {
    type Row = { method: string; path: string; served: boolean; model?: string | null }
    const modelled = (bodies.rows as Row[]).filter((r) => r.served && r.model).map((r) => `${r.method} ${r.path}`)
    expect(modelled.filter((k) => !covered.has(k) && !notCalled.has(k))).toEqual([])
    expect([...notCalled].filter((k) => covered.has(k) || !modelled.includes(k))).toEqual([])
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
