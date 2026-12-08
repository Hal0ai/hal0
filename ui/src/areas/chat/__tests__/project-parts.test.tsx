// @vitest-environment happy-dom
import { act } from 'react'
import { afterEach, beforeEach, describe, expect, test, vi } from 'vitest'
import type { Agent, Project } from '../../../api/v2/types'
import { mount } from '../../../test/mount'
import { Home } from '../Home'
import { ProjectCrumb } from '../ProjectCrumb'
import { ProjectModal } from '../ProjectModal'
import { ProjectPicker } from '../ProjectPicker'
import { dropProjectMeta, resetProjectMeta, setProjectMeta } from '../projectMeta'
import { projectFromRow } from '../projects'

const project: Project = {
  slug: 'website', name: 'Website', path: '/srv/work/website', default_agent: 'hal0', instructions: 'Keep it plain.',
  merge_mode: 'smart', judge_slot: null, protected_paths: [], test_command: null, network_lockdown: false,
}
const other: Project = { ...project, slug: 'docs', name: 'Docs', path: '/srv/work/docs' }
const agent = { name: 'hal0', kind: 'hermes-profile', created_at: '', grants: { slots: ['agent'], default_slot: 'agent', shared: 'read', private_read: true, private_write: true, tools: [], may_run: [] } } as Agent

beforeEach(() => resetProjectMeta())
afterEach(() => {
  document.body.innerHTML = ''
})
const click = (el: Element | null) => {
  if (!el) throw new Error('nothing to click')
  act(() => {
    el.dispatchEvent(new MouseEvent('click', { bubbles: true, cancelable: true }))
  })
}
const items = () => [...document.querySelectorAll('.u-menu-item')].map((e) => e.textContent?.trim())

describe('what is kept here per project', () => {
  test('test_kept_name_agent_and_instructions_fill_what_the_box_does_not_store', () => {
    setProjectMeta('website', { name: 'The site', default_agent: 'builder', instructions: 'Be brief.' })
    const row = { slug: 'website', path: '/srv/work/website', merge_mode: 'smart' as const, judge_slot: null, protected_paths: [], test_command: null, network_lockdown: false }
    const p = projectFromRow(row, { name: 'The site', default_agent: 'builder', instructions: 'Be brief.' })
    expect([p.name, p.default_agent, p.instructions]).toEqual(['The site', 'builder', 'Be brief.'])
    dropProjectMeta('website')
    expect(JSON.parse(localStorage.getItem('hal0.chat.projectMeta') ?? '{}')).toEqual({})
  })
})

describe('the crumb menu', () => {
  const props = { project, onNewChat: vi.fn(), onEdit: vi.fn(), onDetails: vi.fn(), onReach: vi.fn(), onRemoveChat: vi.fn() }
  test('test_remove_chat_from_project_only_when_a_chat_is_open', () => {
    const m = mount(<ProjectCrumb {...props} inChat />)
    click(m.q('.chat-projtop'))
    expect(items()).toEqual(['New chat', 'Edit', 'Details & files', 'Can reach', 'Remove chat from project'])
    click([...document.querySelectorAll('.u-menu-item')].at(-1) ?? null)
    expect(props.onRemoveChat).toHaveBeenCalledOnce()
    m.unmount()
    const n = mount(<ProjectCrumb {...props} inChat={false} />)
    click(n.q('.chat-projtop'))
    expect(items()).not.toContain('Remove chat from project')
    n.unmount()
  })
})

describe('the project picker', () => {
  test('test_picker_says_start_in_for_a_new_chat_and_move_to_for_an_open_one', () => {
    const onPick = vi.fn()
    const m = mount(<ProjectPicker project={null} projects={[project, other]} inChat={false} onPick={onPick} onNewProject={() => {}} />)
    click(m.q('.chat-pchip'))
    expect(document.body.textContent).toContain('Start this chat in')
    // Each project is its name over its path.
    expect(items()).toEqual([`Website${project.path}`, `Docs${other.path}`, 'No project', 'New project…'])
    click([...document.querySelectorAll('.u-menu-item')][1])
    expect(onPick).toHaveBeenCalledWith('docs')
    m.unmount()
    const n = mount(<ProjectPicker project={project} projects={[project]} inChat onPick={() => {}} onNewProject={() => {}} />)
    click(n.q('.chat-pchip'))
    expect(document.body.textContent).toContain('Move this chat to')
    n.unmount()
  })
})

describe('the project form', () => {
  test('test_new_project_name_follows_the_folder_until_typed_and_sends_the_folder', async () => {
    const onSave = vi.fn().mockResolvedValue(undefined)
    const m = mount(<ProjectModal project={null} agents={[agent]} onSave={onSave} onClose={() => {}} />)
    const folder = document.querySelector('.u-modal input.mono') as HTMLInputElement
    Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value')!.set!.call(folder, '/srv/work/blog')
    folder.dispatchEvent(new Event('input', { bubbles: true }))
    await Promise.resolve()
    await new Promise((r) => setTimeout(r, 0))
    click(document.querySelector('.u-modal .u-btn-primary'))
    await new Promise((r) => setTimeout(r, 0))
    expect(onSave).toHaveBeenCalledWith({ path: '/srv/work/blog', name: 'blog', default_agent: 'hal0', instructions: '' })
    m.unmount()
  })

  test('test_editing_shows_the_folder_as_fixed_text', () => {
    const m = mount(<ProjectModal project={project} agents={[agent]} onSave={async () => {}} onClose={() => {}} />)
    expect(document.querySelector('.u-modal input.mono')).toBeNull()
    expect(document.querySelector('.u-modal')?.textContent).toContain('/srv/work/website')
    m.unmount()
  })
})

describe('the project home', () => {
  test('test_home_offers_files_and_past_chats_and_the_folder_chip', () => {
    const onMention = vi.fn()
    const onOpenProject = vi.fn()
    const onOpenSession = vi.fn()
    const m = mount(
      <Home
        agent={agent}
        slot={{ name: 'agent', state: 'loaded' } as never}
        reach={3}
        onOpenReach={() => {}}
        onOpenAgent={() => {}}
        onAsk={() => {}}
        project={project}
        files={['README.md', 'docs/guide.md', 'x.ts']}
        recent={[{ id: 's1', title: 'Landing page', agent: 'hal0', project: 'website', updated_at: '' }]}
        onOpenProject={onOpenProject}
        onMention={onMention}
        onOpenSession={onOpenSession}
      />,
    )
    const text = document.body.textContent ?? ''
    expect(text).toContain('New chat in Website')
    expect(text).toContain('Ask about README.md')
    expect(text).toContain('Continue: Landing page')
    expect(text).not.toContain('Ask about x.ts')
    click([...document.querySelectorAll('.chat-starter')].find((b) => b.textContent?.includes('Ask about README.md')) ?? null)
    expect(onMention).toHaveBeenCalledWith('README.md')
    click([...document.querySelectorAll('.chat-starter')].find((b) => b.textContent?.includes('Continue')) ?? null)
    expect(onOpenSession).toHaveBeenCalledWith('s1')
    click(document.querySelector('[data-tip="Project folder. Opens its details."]'))
    expect(onOpenProject).toHaveBeenCalledWith('website')
    m.unmount()
  })
})
