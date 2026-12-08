// @vitest-environment happy-dom
import { act } from 'react'
import { describe, expect, test, vi } from 'vitest'
import type { AreaQuery } from '../../../api/v2'
import type { Session } from '../../../api/v2/types'
import { mount, type Mounted } from '../../../test/mount'
import { Sessions, type SessionsProps } from '../Sessions'
import { resetPrefs } from '../sessionPrefs'

const NOW = new Date('2026-12-09T12:00:00Z')

const session = (id: string, updated_at: string, title = id, project: string | null = null, agent = 'hal0'): Session => ({
  id,
  title,
  agent,
  project,
  updated_at,
})

const ok = (data: Session[]): AreaQuery<Session[]> => ({ status: 'ok', data })

async function pick(m: Mounted, label: string): Promise<void> {
  const item = m.all('.u-menu-item').find((i) => i.textContent === label)
  if (!item) throw new Error(`no menu item "${label}"`)
  await act(async () => {
    item.dispatchEvent(new MouseEvent('click', { bubbles: true }))
  })
}

describe('conversation list', () => {
  test('test_groups_follow_group_by', () => {
    const list = [
      session('a', '2026-12-09T08:00:00Z', 'Landing page', 'website', 'hal0'),
      session('b', '2026-12-08T08:00:00Z', 'Pricing page', 'website', 'builder'),
      session('c', '2026-12-09T08:00:00Z', 'Notes', null, 'hal0'),
    ]
    const m = mount(
      <Sessions
        sessions={ok(list)}
        groupBy="date"
        activeId={null}
        onOpen={() => {}}
        onNew={() => {}}
        onRename={async () => {}}
        onDelete={async () => {}}
        onGroupBy={() => {}}
        groupLabels={{ website: 'Website' }}
        now={NOW}
      />,
    )
    expect(m.all('.chat-sgroup-title > span:first-child').map((g) => g.textContent)).toEqual(['Today', 'Yesterday'])
    m.unmount()

    const m2 = mount(
      <Sessions
        sessions={ok(list)}
        groupBy="project"
        activeId={null}
        onOpen={() => {}}
        onNew={() => {}}
        onRename={async () => {}}
        onDelete={async () => {}}
        onGroupBy={() => {}}
        groupLabels={{ website: 'Website' }}
        now={NOW}
      />,
    )
    expect(m2.all('.chat-sgroup-title > span:first-child').map((g) => g.textContent)).toEqual(['Website', 'No project'])
    m.unmount()

    const m3 = mount(
      <Sessions
        sessions={ok(list)}
        groupBy="agent"
        activeId={null}
        onOpen={() => {}}
        onNew={() => {}}
        onRename={async () => {}}
        onDelete={async () => {}}
        onGroupBy={() => {}}
        groupLabels={{ website: 'Website' }}
        now={NOW}
      />,
    )
    expect(m3.all('.chat-sgroup-title > span:first-child').map((g) => g.textContent)).toEqual(['hal0', 'builder'])
    m.unmount()
  })

  test('test_open_sets_route_id', async () => {
    const onOpen = vi.fn()
    const m = mount(
      <Sessions
        sessions={ok([session('a', '2026-12-09T08:00:00Z', 'Landing page')])}
        groupBy="date"
        activeId={null}
        onOpen={onOpen}
        onNew={() => {}}
        onRename={async () => {}}
        onDelete={async () => {}}
        onGroupBy={() => {}}
        now={NOW}
      />,
    )
    await m.click('.chat-sess')
    expect(onOpen).toHaveBeenCalledWith('a')
    m.unmount()
  })

  test('test_rename_inline_commit_and_escape_cancels', async () => {
    const onRename = vi.fn(async () => {})
    const m = mount(
      <Sessions
        sessions={ok([session('a', '2026-12-09T08:00:00Z', 'Landing page')])}
        groupBy="date"
        activeId={null}
        onOpen={() => {}}
        onNew={() => {}}
        onRename={onRename}
        onDelete={async () => {}}
        onGroupBy={() => {}}
        now={NOW}
      />,
    )
    await m.click('.chat-row-menu')
    await pick(m, 'Rename')
    expect(m.all('.chat-rename')).toHaveLength(1)
    await m.type('.chat-rename input', 'Pricing page')
    await act(async () => {
      m.q('.chat-rename input').dispatchEvent(new KeyboardEvent('keydown', { key: 'Enter', bubbles: true }))
    })
    expect(onRename).toHaveBeenCalledWith('a', 'Pricing page')

    await m.click('.chat-row-menu')
    await pick(m, 'Rename')
    await act(async () => {
      m.q('.chat-rename input').dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape', bubbles: true }))
    })
    expect(onRename).toHaveBeenCalledTimes(1)
    expect(m.text()).toContain('Landing page')
    m.unmount()
  })

  test('test_delete_asks_and_keeps_row_on_failure', async () => {
    const onDelete = vi.fn(async () => {
      throw new Error('the server said no')
    })
    const m = mount(
      <Sessions
        sessions={ok([session('a', '2026-12-09T08:00:00Z', 'Landing page')])}
        groupBy="date"
        activeId={null}
        onOpen={() => {}}
        onNew={() => {}}
        onRename={async () => {}}
        onDelete={onDelete}
        onGroupBy={() => {}}
        now={NOW}
      />,
    )
    await m.click('.chat-row-menu')
    await pick(m, 'Delete')
    const confirm = document.querySelector('.u-modal .u-btn-danger') as HTMLButtonElement
    expect(confirm).toBeTruthy()
    await act(async () => {
      confirm.dispatchEvent(new MouseEvent('click', { bubbles: true }))
    })
    expect(onDelete).toHaveBeenCalledWith('a')
    expect(m.text()).toContain('Landing page')
    expect(document.querySelector('.u-modal .u-banner-err')).toBeTruthy()
    m.unmount()
  })

  test('test_unavailable_state_still_allows_new_chat', () => {
    const onNew = vi.fn()
    const m = mount(
      <Sessions
        sessions={{ status: 'unavailable', reason: 'This part is not built yet.', retry: () => {} }}
        groupBy="date"
        activeId={null}
        onOpen={() => {}}
        onNew={onNew}
        onRename={async () => {}}
        onDelete={async () => {}}
        onGroupBy={() => {}}
        now={NOW}
      />,
    )
    expect(m.all('.u-banner-warn')).toHaveLength(1)
    expect(m.text()).toContain('New chat')
    m.unmount()
  })

  test('test_long_title_ellipsis_with_tip', () => {
    const title = 'Pricing page with a monthly and yearly toggle, copy and tests for both'
    const m = mount(
      <Sessions
        sessions={ok([session('a', '2026-12-09T08:00:00Z', title)])}
        groupBy="date"
        activeId={null}
        onOpen={() => {}}
        onNew={() => {}}
        onRename={async () => {}}
        onDelete={async () => {}}
        onGroupBy={() => {}}
        now={NOW}
      />,
    )
    const cell = m.q('.chat-sess')
    expect(cell.getAttribute('data-tip')).toBe(`${title} · hal0 · No project`)
    m.unmount()
  })

  describe('pins, order, projects', () => {
    const list = [
      session('a', '2026-12-09T08:00:00Z', 'Landing page', 'website'),
      session('b', '2026-12-09T07:00:00Z', 'Pricing page', 'website'),
      session('c', '2026-12-09T06:00:00Z', 'Notes', null),
    ]
    const props = (over: Partial<SessionsProps> = {}): SessionsProps => ({
      sessions: ok(list),
      groupBy: 'project',
      activeId: null,
      onOpen: () => {},
      onNew: () => {},
      onRename: async () => {},
      onDelete: async () => {},
      onGroupBy: () => {},
      projects: [
        { slug: 'website', name: 'Website' },
        { slug: 'docs', name: 'Docs' },
      ],
      now: NOW,
      ...over,
    })
    const titles = (m: Mounted) => m.all('.chat-sess-title').map((t) => t.textContent)
    const groupTitles = (m: Mounted) => m.all('.chat-sgroup-title > span:first-child').map((t) => t.textContent)
    const rowMenu = async (m: Mounted, title: string) => {
      const row = m.all('.chat-srow').find((r) => r.textContent?.includes(title))!
      await act(async () => {
        ;(row.querySelector('.chat-row-menu') as HTMLElement).click()
      })
    }

    test('test_pin_moves_a_chat_to_a_pinned_group_and_back', async () => {
      resetPrefs()
      const m = mount(<Sessions {...props()} />)
      await rowMenu(m, 'Notes')
      await pick(m, 'Pin to top')
      expect(groupTitles(m)[0]).toBe('Pinned')
      expect(titles(m)[0]).toBe('Notes')
      expect(m.q('.chat-snote').textContent).toMatch(/browser/)
      await rowMenu(m, 'Notes')
      await pick(m, 'Unpin')
      expect(groupTitles(m)).not.toContain('Pinned')
      m.unmount()
    })

    test('test_move_down_reorders_within_the_group', async () => {
      resetPrefs()
      const m = mount(<Sessions {...props()} />)
      await rowMenu(m, 'Landing page')
      await pick(m, 'Move down')
      expect(titles(m).slice(0, 2)).toEqual(['Pricing page', 'Landing page'])
      m.unmount()
    })

    test('test_project_radio_moves_a_chat_and_no_project_clears_it', async () => {
      resetPrefs()
      const m = mount(<Sessions {...props()} />)
      await rowMenu(m, 'Notes')
      const radios = m.all('[role=menuitemradio]').map((r) => r.textContent)
      expect(radios).toEqual(['Website', 'Docs', 'No project'])
      await pick(m, 'Docs')
      const docs = m.all('.chat-sgroup').find((g) => g.textContent?.startsWith('Docs'))!
      expect(docs.textContent).toContain('Notes')
      await rowMenu(m, 'Notes')
      await pick(m, 'No project')
      expect(m.all('.chat-sgroup').find((g) => g.textContent?.startsWith('Docs'))!.textContent).not.toContain('Notes')
      m.unmount()
    })

    test('test_project_group_collapses_and_offers_its_actions', async () => {
      resetPrefs()
      const open = vi.fn()
      const newIn = vi.fn()
      const m = mount(<Sessions {...props({ onOpenProject: open, onNewChatIn: newIn })} />)
      await m.click('.chat-gtitle')
      expect(open).toHaveBeenCalledWith('website')
      await m.click('.chat-gbtn[aria-label^="New chat here"]')
      expect(newIn).toHaveBeenCalledWith('website')
      await m.click('.chat-gcaret')
      expect(titles(m)).toEqual(['Notes'])
      m.unmount()
    })

    test('test_project_menu_hides_actions_the_area_cannot_do', async () => {
      resetPrefs()
      const m = mount(<Sessions {...props()} />)
      await act(async () => {
        ;(m.q('.chat-gmenu') as HTMLElement).click()
      })
      expect(m.all('.u-menu-item').map((i) => i.textContent)).toEqual(['Move up', 'Move down'])
      expect(m.all('.chat-newproj')).toHaveLength(0)
      m.unmount()
    })

    test('test_new_project_row_and_close_button', async () => {
      resetPrefs()
      const onNewProject = vi.fn()
      const onClose = vi.fn()
      const m = mount(<Sessions {...props({ onNewProject, onClose })} />)
      await m.click('.chat-newproj')
      expect(onNewProject).toHaveBeenCalled()
      await m.click('.chat-sessclose')
      expect(onClose).toHaveBeenCalled()
      m.unmount()
    })

    test('test_dropping_a_chat_on_a_project_group_moves_it', async () => {
      resetPrefs()
      const m = mount(<Sessions {...props()} />)
      const row = m.all('.chat-srow').find((r) => r.textContent?.includes('Notes'))!
      const docs = m.all('.chat-sgroup').find((g) => g.textContent?.startsWith('Docs'))!
      await act(async () => {
        row.dispatchEvent(new Event('dragstart', { bubbles: true }))
      })
      await act(async () => {
        docs.dispatchEvent(new Event('dragover', { bubbles: true, cancelable: true }))
      })
      await act(async () => {
        docs.dispatchEvent(new Event('drop', { bubbles: true, cancelable: true }))
      })
      expect(m.all('.chat-sgroup').find((g) => g.textContent?.startsWith('Docs'))!.textContent).toContain('Notes')
      m.unmount()
    })
  })
})
