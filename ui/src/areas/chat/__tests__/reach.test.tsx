// @vitest-environment happy-dom
import { act } from 'react'
import { describe, expect, test, vi } from 'vitest'
import type { Agent, Grants, Project, SlotLike } from '../../../api/v2/types'
import { mount } from '../../../test/mount'
import { ReachDrawer } from '../ReachDrawer'

const slot = (name: string, type: string, labels?: string[]): SlotLike =>
  ({ name, type, labels, device: 'gpu-rocm', model: 'qwen3.8-27b-q4_k_m', state: 'loaded', metrics: {} }) as unknown as SlotLike

const SLOTS = [slot('agent', 'llm'), slot('code', 'llm'), slot('embed', 'embedding'), slot('stt', 'transcription')]

const agent: Agent = {
  name: 'hal0',
  kind: 'hermes-profile',
  created_at: '2026-12-08T09:00:00Z',
  grants: {
    slots: ['agent'],
    default_slot: 'agent',
    shared: 'read',
    private_read: true,
    private_write: false,
    tools: ['hal0-memory'],
    may_run: ['builder'],
  },
}

const project: Project = {
  slug: 'website',
  name: 'Website',
  path: '/srv/work/website',
  default_agent: 'hal0',
  instructions: '',
  merge_mode: 'smart',
  judge_slot: 'fast',
  protected_paths: [],
  test_command: 'npm test',
  network_lockdown: false,
}

describe('can reach', () => {
  test('test_reach_lists_what_the_agent_can_reach_and_edits_grants', async () => {
    const onPatchGrants = vi.fn(async (_g: Grants) => {})
    const m = mount(
      <ReachDrawer agent={agent} slots={SLOTS} project={project} open onClose={() => {}} onPatchGrants={onPatchGrants} />,
    )
    const drawer = document.querySelector('.u-drawer') as HTMLElement
    expect(drawer.textContent).toContain('hal0-memory')
    expect(drawer.textContent).toContain('builder')
    expect(drawer.textContent).toContain('/srv/work/website')

    const toggle = drawer.querySelector('[data-slot="code"] button[role="switch"]') as HTMLButtonElement
    expect(toggle.getAttribute('aria-checked')).toBe('false')
    await act(async () => {
      toggle.dispatchEvent(new MouseEvent('click', { bubbles: true }))
    })
    expect(onPatchGrants).toHaveBeenCalledTimes(1)
    const next = onPatchGrants.mock.calls[0][0] as Grants
    expect(next.slots).toEqual(['agent', 'code'])
    m.unmount()
  })

  test('test_reach_slot_list_has_no_utility_slots', () => {
    const m = mount(
      <ReachDrawer agent={agent} slots={SLOTS} project={null} open onClose={() => {}} onPatchGrants={async () => {}} />,
    )
    const drawer = document.querySelector('.u-drawer') as HTMLElement
    const listed = [...drawer.querySelectorAll('[data-slot]')].map((r) => r.getAttribute('data-slot'))
    expect(listed).toEqual(['agent', 'code'])
    expect(drawer.textContent).not.toContain('embed')
    expect(drawer.textContent).not.toContain('stt')
    m.unmount()
  })
})
