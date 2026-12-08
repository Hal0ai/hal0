// @vitest-environment happy-dom
import { act } from 'react'
import { describe, expect, test, vi } from 'vitest'
import type { Agent, Project, Session, SlotLike } from '../../../api/v2/types'
import { mount } from '../../../test/mount'
import { MergingSettings } from '../MergingSettings'
import { ProjectDrawer } from '../ProjectDrawer'
import { ProjectModal } from '../ProjectModal'

const slot = (name: string, type: string): SlotLike =>
  ({ name, type, device: 'gpu-rocm', model: 'qwen3.8-27b-q4_k_m', state: 'loaded', metrics: {} }) as unknown as SlotLike

const SLOTS = [slot('agent', 'llm'), slot('code', 'llm'), slot('fast', 'llm')]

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
    tools: [],
    may_run: [],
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
  protected_paths: ['docs/**'],
  test_command: 'npm test',
  network_lockdown: false,
}

const sessions: Session[] = [{ id: 'sess-1', title: 'Landing page', agent: 'hal0', project: 'website', updated_at: '2026-12-08T11:00:00Z' }]

async function type(sel: string, value: string): Promise<void> {
  const el = document.querySelector(sel) as HTMLInputElement
  await act(async () => {
    Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value')?.set?.call(el, value)
    el.dispatchEvent(new Event('input', { bubbles: true }))
  })
}

describe('project modal', () => {
  test('test_project_name_required_and_slug_previewed', async () => {
    const m = mount(<ProjectModal project={null} agents={[agent]} onSave={async () => {}} onClose={() => {}} />)
    const create = document.querySelector('.u-modal .u-btn-primary') as HTMLButtonElement
    expect(create.disabled).toBe(true)
    await type('.u-modal input', 'Pricing page')
    expect(create.disabled).toBe(false)
    const chip = document.querySelector('.u-modal .chat-tag-label') as HTMLElement
    expect(chip.textContent).toBe('Pricing page')
    expect(document.querySelector('.u-modal .chat-tag-label')?.textContent).not.toContain(':')
    m.unmount()
  })
})

describe('project drawer', () => {
  test('test_delete_needs_typed_name_and_keeps_the_folder', async () => {
    const m = mount(
      <ProjectDrawer
        project={project}
        agents={[agent]}
        sessions={sessions}
        slots={SLOTS}
        leadSlot="agent"
        open
        onClose={() => {}}
        onEdit={() => {}}
        onDelete={async () => {}}
        onChange={async () => {}}
      />,
    )
    const deleteButton = [...document.querySelectorAll('.u-drawer .u-btn')].find((b) => b.textContent === 'Delete') as HTMLButtonElement
    await act(async () => {
      deleteButton.dispatchEvent(new MouseEvent('click', { bubbles: true }))
    })
    const confirm = document.querySelector('.u-modal .u-btn-danger') as HTMLButtonElement
    expect(confirm.disabled).toBe(true)
    const input = document.querySelector('.u-modal input') as HTMLInputElement
    await act(async () => {
      Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value')?.set?.call(input, 'Website')
      input.dispatchEvent(new Event('input', { bubbles: true }))
    })
    expect(confirm.disabled).toBe(false)
    // Chats are kept or deleted; there is no option to delete the folder.
    expect(document.querySelectorAll('.u-modal [role="switch"]')).toHaveLength(0)
    const options = [...document.querySelectorAll('.u-modal .u-seg-opt')].map((b) => b.textContent)
    expect(options).toEqual(['Keep the chats', 'Delete the chats'])
    expect(document.querySelector('.u-modal')?.textContent).toContain('stay on disk')
    m.unmount()
  })

  test('test_project_delete_failure_keeps_project', async () => {
    const onDelete = vi.fn(async () => {
      throw new Error('the server said no')
    })
    const m = mount(
      <ProjectDrawer
        project={project}
        agents={[agent]}
        sessions={sessions}
        slots={SLOTS}
        leadSlot="agent"
        open
        onClose={() => {}}
        onEdit={() => {}}
        onDelete={onDelete}
        onChange={async () => {}}
      />,
    )
    const deleteButton = [...document.querySelectorAll('.u-drawer .u-btn')].find((b) => b.textContent === 'Delete') as HTMLButtonElement
    await act(async () => {
      deleteButton.dispatchEvent(new MouseEvent('click', { bubbles: true }))
    })
    const input = document.querySelector('.u-modal input') as HTMLInputElement
    await act(async () => {
      Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value')?.set?.call(input, 'Website')
      input.dispatchEvent(new Event('input', { bubbles: true }))
    })
    const confirm = document.querySelector('.u-modal .u-btn-danger') as HTMLButtonElement
    await act(async () => {
      confirm.dispatchEvent(new MouseEvent('click', { bubbles: true }))
    })
    expect(onDelete).toHaveBeenCalledTimes(1)
    expect(document.querySelector('.u-drawer')).toBeTruthy()
    expect(document.querySelector('.u-modal .u-banner-err')).toBeTruthy()
    m.unmount()
  })
})

describe('merging settings', () => {
  const settings = (over: Partial<Project> = {}) => (
    <MergingSettings project={{ ...project, ...over }} slots={SLOTS} leadSlot="agent" onChange={async () => {}} />
  )

  test('test_merge_mode_default_is_smart', () => {
    const m = mount(settings())
    const smart = [...m.all('.u-seg-opt')].find((b) => b.textContent === 'Smart')
    expect(smart?.getAttribute('data-tip')).toContain('default')
    m.unmount()
  })

  test('test_judge_slot_cannot_be_the_lead_slot', () => {
    const m = mount(settings())
    const select = m.q('select') as HTMLSelectElement
    const values = [...select.options].map((o) => o.value)
    expect(values).not.toContain('agent')
    expect(values).toContain('fast')
    m.unmount()
  })

  test('test_smart_without_judge_slot_or_test_command_shows_it_will_ask', () => {
    const m = mount(settings({ judge_slot: null, test_command: null }))
    expect(m.text()).toContain('Smart and auto will ask')
    m.unmount()
  })

  test('test_built_in_protected_paths_cannot_be_removed', () => {
    const m = mount(settings())
    const floors = m.all('.u-chip-warn')
    expect(floors.length).toBeGreaterThan(0)
    for (const floor of floors) expect(floor.querySelector('button')).toBeNull()
    const custom = m.all('.u-chip').find((c) => c.textContent?.includes('docs/**'))
    expect(custom?.querySelector('button')).toBeTruthy()
    m.unmount()
  })

  test('test_added_path_rejects_empty_and_duplicate', async () => {
    const onChange = vi.fn(async () => {})
    const m = mount(
      <MergingSettings project={project} slots={SLOTS} leadSlot="agent" onChange={onChange} />,
    )
    const add = [...m.all('.u-btn')].find((b) => b.textContent === 'Add') as HTMLButtonElement
    await act(async () => {
      add.dispatchEvent(new MouseEvent('click', { bubbles: true }))
    })
    expect(m.q('.chat-error').textContent).toContain('Type a path')

    const input = m.q('.chat-protected-add input') as HTMLInputElement
    await act(async () => {
      Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value')?.set?.call(input, 'docs/**')
      input.dispatchEvent(new Event('input', { bubbles: true }))
    })
    await act(async () => {
      add.dispatchEvent(new MouseEvent('click', { bubbles: true }))
    })
    expect(m.q('.chat-error').textContent).toContain('already')
    expect(onChange).not.toHaveBeenCalled()
    m.unmount()
  })

  test('test_lockdown_switch_is_disabled_and_marked_later', () => {
    const m = mount(settings())
    const lockdown = m.q('.chat-lockdown button[role="switch"]') as HTMLButtonElement
    expect(lockdown.disabled).toBe(true)
    expect(m.q('.chat-lockdown .u-chip').textContent).toBe('later')
    m.unmount()
  })
})
