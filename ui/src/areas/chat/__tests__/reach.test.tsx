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

const builder: Agent = { ...agent, name: 'builder', grants: { ...agent.grants, tools: [], may_run: [] } }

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
      <ReachDrawer agent={agent} agents={[agent, builder]} onOpenAgents={() => {}} slots={SLOTS} project={project} open onClose={() => {}} onPatchGrants={onPatchGrants} />,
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
      <ReachDrawer agent={agent} agents={[agent, builder]} onOpenAgents={() => {}} slots={SLOTS} project={null} open onClose={() => {}} onPatchGrants={async () => {}} />,
    )
    const drawer = document.querySelector('.u-drawer') as HTMLElement
    const listed = [...drawer.querySelectorAll('[data-slot]')].map((r) => r.getAttribute('data-slot'))
    expect(listed).toEqual(['agent', 'code'])
    expect(drawer.textContent).not.toContain('embed')
    // A speech slot is a Voice row, not a slot row.
    expect([...drawer.querySelectorAll('[data-voice-slot]')].map((r) => r.getAttribute('data-voice-slot'))).toEqual(['stt'])
    m.unmount()
  })

  test('test_reach_tools_and_may_run_are_switches_limited_to_what_the_box_knows', async () => {
    const onPatchGrants = vi.fn(async (_g: Grants) => {})
    const m = mount(
      <ReachDrawer agent={agent} agents={[agent, builder]} slots={SLOTS} project={null} open onClose={() => {}} onPatchGrants={onPatchGrants} onOpenAgents={() => {}} />,
    )
    const drawer = document.querySelector('.u-drawer') as HTMLElement
    const tools = [...drawer.querySelectorAll('[data-tool]')].map((r) => r.getAttribute('data-tool'))
    expect(tools).toEqual(['hal0-admin', 'hal0-memory', 'hal0-agents'])
    const admin = drawer.querySelector('[data-tool="hal0-admin"] button[role="switch"]') as HTMLButtonElement
    await act(async () => {
      admin.dispatchEvent(new MouseEvent('click', { bubbles: true }))
    })
    expect((onPatchGrants.mock.calls[0][0] as Grants).tools).toEqual(['hal0-memory', 'hal0-admin'])
    // May run lists the other agents only, and a switch off removes the name.
    const others = [...drawer.querySelectorAll('[data-agent]')].map((r) => r.getAttribute('data-agent'))
    expect(others).toEqual(['builder'])
    const run = drawer.querySelector('[data-agent="builder"] button[role="switch"]') as HTMLButtonElement
    expect(run.getAttribute('aria-checked')).toBe('true')
    await act(async () => {
      run.dispatchEvent(new MouseEvent('click', { bubbles: true }))
    })
    expect((onPatchGrants.mock.calls[1][0] as Grants).may_run).toEqual([])
    m.unmount()
  })

  test('test_reach_footer_opens_the_agent_page', async () => {
    const onOpenAgents = vi.fn()
    const m = mount(
      <ReachDrawer agent={agent} agents={[agent]} slots={SLOTS} project={null} open onClose={() => {}} onPatchGrants={async () => {}} onOpenAgents={onOpenAgents} />,
    )
    const btn = [...document.querySelectorAll('.u-ov-foot button')][0] as HTMLButtonElement
    await act(async () => {
      btn.dispatchEvent(new MouseEvent('click', { bubbles: true }))
    })
    expect(onOpenAgents).toHaveBeenCalledWith('hal0')
    m.unmount()
  })
})
