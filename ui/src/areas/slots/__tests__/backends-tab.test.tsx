// @vitest-environment happy-dom
import { act } from 'react'
import { describe, expect, test } from 'vitest'
import { mount } from '../../../test/mount'
import { BackendsTab } from '../BackendsTab'
import { backendRows } from '../rows'

const images = [
  { id: 'standard', image: 'ghcr.invalid/hal0/llamacpp-standard', tag: '2026.12.1', tags: [{ tag: '2026.12.1' }, { tag: '2026.11.4' }] },
]

const families = [
  {
    family: 'standard',
    effective_ref: 'ghcr.invalid/hal0/llamacpp-standard:2026.12.1',
    store_state: 'present',
    slots: ['agent', 'code'],
    newest_release: { tag: '2026.12.4' },
    update_available: true,
  },
  {
    family: 'kokoro',
    effective_ref: 'ghcr.invalid/hal0/kokoro:2026.12.1',
    store_state: 'missing',
    slots: [],
    newest_release: { tag: '2026.12.1' },
    update_available: false,
  },
]

const backends = backendRows(images, families)

const q = (sel: string): HTMLElement => {
  const el = document.body.querySelector<HTMLElement>(sel)
  if (!el) throw new Error(`no element matches "${sel}"`)
  return el
}

function tab() {
  return mount(<BackendsTab backends={backends} pending={null} onAction={() => undefined} />)
}

const rows = (m: ReturnType<typeof tab>) => m.all('.u-list-row[data-list=backends]:not(.u-list-head)')

async function openMenu(m: ReturnType<typeof tab>, row: number): Promise<void> {
  const dots = rows(m)[row].querySelector<HTMLElement>('.slots-acts .u-menu .u-iconbtn')
  await act(async () => {
    dots?.dispatchEvent(new MouseEvent('click', { bubbles: true, cancelable: true }))
  })
}

const menuItem = (label: string) =>
  [...document.body.querySelectorAll<HTMLElement>('[role=menuitem]')].find((b) => (b.textContent ?? '').trim() === label)

describe('backends tab', () => {
  test('test_every_backend_name_is_engine_dot_device', () => {
    const m = tab()
    for (const cell of m.all('[role=cell][data-col=backend]')) {
      expect(cell.textContent).toContain(' · ')
      expect(cell.textContent).not.toContain(':')
    }
    expect(m.all('[role=cell][data-col=backend]')[0].textContent).toBe('llama.cpp · ROCm')
    m.unmount()
  })

  test('test_no_visible_runner_or_recipe_word', () => {
    const m = tab()
    expect(m.text().toLowerCase()).not.toContain('runner')
    expect(m.text().toLowerCase()).not.toContain('recipe')
    m.unmount()
  })

  test('test_update_restart_notice_names_affected_slots', async () => {
    const m = tab()
    const update = rows(m)[0].querySelector<HTMLElement>('.slots-acts [aria-label^=Update]')
    await act(async () => {
      update?.dispatchEvent(new MouseEvent('click', { bubbles: true, cancelable: true }))
    })
    expect(q('.u-modal').textContent).toContain('agent')
    expect(q('.u-modal').textContent).toContain('code')
    expect(q('.u-modal').textContent).toContain('2026.12.4')
    m.unmount()
  })

  test('test_no_rollback_or_remove_control_that_the_box_cannot_honour', async () => {
    const m = mount(<BackendsTab backends={backendRows(images, families)} pending={null} onAction={() => undefined} />)
    expect(m.text()).not.toContain('Roll back')
    expect(m.text()).not.toContain('Remove')
    expect(m.text()).toContain('Can be installed')
    m.unmount()
  })
  test('test_build_is_the_tag_the_route_names_never_a_digest', () => {
    const rows = backendRows([], [{ family: 'standard', effective_ref: 'ghcr.invalid/x/std:b12816@sha256:' + 'a'.repeat(64), build: 'b12816', store_state: 'present', slots: [] }])
    expect(rows[0].build).toBe('b12816')
    const noBuild = backendRows([], [{ family: 'standard', effective_ref: 'ghcr.invalid/x/std@sha256:' + 'a'.repeat(64), store_state: 'present', slots: [] }])
    expect(noBuild[0].build).toBe('–')
  })
})
