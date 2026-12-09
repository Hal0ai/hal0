// @vitest-environment happy-dom
import { act } from 'react'
import { describe, expect, test, vi } from 'vitest'
import { mount } from '../../test/mount'
import { Button, ConfirmModal, Drawer, Menu, Modal, Tip, ToastHost, toast } from '..'
import { useToastStore } from '../toastStore'

const key = (k: string, init: KeyboardEventInit = {}) =>
  act(async () => {
    document.dispatchEvent(new KeyboardEvent('keydown', { key: k, bubbles: true, cancelable: true, ...init }))
  })
const doc = (sel: string) => document.querySelector<HTMLElement>(sel)
const docClick = (el: HTMLElement) =>
  act(async () => {
    el.dispatchEvent(new MouseEvent('click', { bubbles: true, cancelable: true }))
  })
const docType = (el: HTMLInputElement, v: string) =>
  act(async () => {
    Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value')?.set?.call(el, v)
    el.dispatchEvent(new Event('input', { bubbles: true }))
  })

describe('overlays', () => {
  test('test_tip_text_reachable_by_keyboard_focus', () => {
    const m = mount(<Tip text="Full text"><span>x</span></Tip>)
    const el = m.q('[data-tip]')
    expect(el.getAttribute('data-tip')).toBe('Full text')
    expect(el.tabIndex).toBe(0)
    m.unmount()
  })

  test('test_menu_opens_closes_on_escape_and_returns_focus', async () => {
    const onSelect = vi.fn()
    const m = mount(<Menu label="Actions" items={[{ key: 'a', label: 'Do', onSelect }]} trigger={<button id="t">open</button>} />)
    m.q('#t').focus()
    await m.click('#t')
    expect(m.all('[role=menuitem]')).toHaveLength(1)
    await key('Escape')
    expect(m.all('[role=menuitem]')).toHaveLength(0)
    expect(document.activeElement).toBe(m.q('#t'))
    m.unmount()
  })

  test('test_drawer_and_modal_trap_focus_and_close_on_escape', async () => {
    const onClose = vi.fn()
    const m = mount(<Drawer title="D" open onClose={onClose}><button id="a">a</button><button id="b">b</button></Drawer>)
    expect(doc('[role=dialog]')).toBeTruthy()
    const items = [...document.querySelectorAll<HTMLElement>('[role=dialog] button')]
    items[items.length - 1].focus()
    await key('Tab')
    expect(document.activeElement).toBe(items[0])
    await key('Escape')
    expect(onClose).toHaveBeenCalledOnce()
    m.unmount()
    const onClose2 = vi.fn()
    const m2 = mount(<Modal title="M" open onClose={onClose2}>body</Modal>)
    await key('Escape')
    expect(onClose2).toHaveBeenCalledOnce()
    m2.unmount()
  })

  test('test_modal_close_restores_focus_to_trigger', async () => {
    function Host({ open }: { open: boolean }) {
      return (
        <div>
          <button id="opener">o</button>
          <Modal title="M" open={open} onClose={() => {}}><button>in</button></Modal>
        </div>
      )
    }
    const m = mount(<Host open={false} />)
    m.q('#opener').focus()
    const m2 = mount(<Host open />)
    expect(document.activeElement).not.toBe(m.q('#opener'))
    m2.unmount()
    expect(document.activeElement).toBe(m.q('#opener'))
    m.unmount()
  })

  test('test_confirm_stays_locked_while_the_name_is_unknown', () => {
    const m = mount(<ConfirmModal title="Delete" open onClose={() => {}} onConfirm={vi.fn()} confirmLabel="Delete" typeToConfirm="">x</ConfirmModal>)
    const confirm = [...document.querySelectorAll<HTMLButtonElement>('footer button')].find((b) => b.textContent === 'Delete')!
    expect(confirm.disabled).toBe(true)
    m.unmount()
  })

  test('test_confirm_needs_exact_name', async () => {
    const onConfirm = vi.fn().mockResolvedValue(undefined)
    const m = mount(<ConfirmModal title="Delete" open onClose={() => {}} onConfirm={onConfirm} confirmLabel="Delete" typeToConfirm="Alpha">x</ConfirmModal>)
    const confirm = () => [...document.querySelectorAll<HTMLButtonElement>('footer button')].find((b) => b.textContent === 'Delete')!
    const input = doc('input') as HTMLInputElement
    expect(confirm().disabled).toBe(true)
    await docType(input, 'alpha')
    expect(confirm().disabled).toBe(true)
    await docType(input, 'Alpha ')
    expect(confirm().disabled).toBe(true)
    await docType(input, 'Alpha')
    expect(confirm().disabled).toBe(false)
    m.unmount()
  })

  test('test_confirm_pending_blocks_second_click', async () => {
    let release: () => void = () => {}
    const onConfirm = vi.fn(() => new Promise<void>((r) => { release = r }))
    const m = mount(<ConfirmModal title="T" open onClose={() => {}} onConfirm={onConfirm} confirmLabel="Go">x</ConfirmModal>)
    const go = () => [...document.querySelectorAll<HTMLButtonElement>('footer button')].find((b) => b.textContent === 'Go')!
    await docClick(go())
    await docClick(go())
    expect(onConfirm).toHaveBeenCalledOnce()
    await act(async () => release())
    m.unmount()
  })

  test('test_confirm_failure_keeps_modal_open_and_shows_error', async () => {
    const onClose = vi.fn()
    const m = mount(<ConfirmModal title="T" open onClose={onClose} onConfirm={() => Promise.reject(new Error('boom'))} confirmLabel="Go">x</ConfirmModal>)
    await docClick([...document.querySelectorAll<HTMLButtonElement>('footer button')].find((b) => b.textContent === 'Go')!)
    expect(onClose).not.toHaveBeenCalled()
    expect(doc('[role=alert]')?.textContent).toContain('boom')
    m.unmount()
  })

  test('test_toast_undo_calls_handler_once', async () => {
    useToastStore.setState({ items: [] })
    const undo = vi.fn()
    const m = mount(<ToastHost />)
    await act(async () => toast('Removed', undo))
    const btn = doc('.u-toast button')!
    await docClick(btn)
    await docClick(btn)
    expect(undo).toHaveBeenCalledOnce()
    expect(useToastStore.getState().items).toHaveLength(0)
    m.unmount()
  })

  test('test_button_is_exported_for_footers', () => {
    expect(Button).toBeTypeOf('function')
  })
})

describe('shell anatomy', () => {
  test('test_modal_shows_title_purpose_notice_and_footer_zones', () => {
    const { container, unmount } = mount(
      <Modal open title="Import" purpose="Bring a profile in" notice={<p>Failed: bad file</p>} onClose={() => {}} footer={<button>Go</button>} danger={<button>Delete</button>} why="Pick a file first" size="lg">
        <p>body</p>
      </Modal>,
    )
    const dlg = document.querySelector('[role="dialog"]')!
    expect(dlg.className).toContain('u-modal-lg')
    expect(document.querySelector('.u-ov-purpose')?.textContent).toBe('Bring a profile in')
    expect(document.querySelector('.u-ov-notice')?.textContent).toContain('bad file')
    expect(document.querySelector('.u-ov-foot .u-ov-danger')?.textContent).toBe('Delete')
    expect(document.querySelector('.u-ov-why')?.textContent).toBe('Pick a file first')
    void container
    unmount()
  })

  test('test_empty_notice_zone_is_not_rendered', () => {
    const { unmount } = mount(<Drawer open title="D" onClose={() => {}}>x</Drawer>)
    expect(document.querySelector('.u-ov-notice')).toBeNull()
    expect(document.querySelector('.u-ov-foot')).toBeNull()
    unmount()
  })

  test('test_pending_locks_body_and_ignores_escape', async () => {
    const onClose = vi.fn()
    const { unmount } = mount(<Modal open pending title="P" onClose={onClose} footer={<button>Go</button>}><input /></Modal>)
    expect(document.querySelector('fieldset.u-ov-fs')?.hasAttribute('disabled')).toBe(true)
    expect(document.querySelector('[role="dialog"]')?.getAttribute('aria-busy')).toBe('true')
    await key('Escape')
    expect(onClose).not.toHaveBeenCalled()
    unmount()
  })

  test('test_escape_closes_when_idle_and_drawer_width_class', async () => {
    const onClose = vi.fn()
    const { unmount } = mount(<Drawer open wide title="D" onClose={onClose}>x</Drawer>)
    expect(document.querySelector('.u-drawer')?.className).toContain('u-drawer-wide')
    await key('Escape')
    expect(onClose).toHaveBeenCalledTimes(1)
    unmount()
  })
})

describe('layers', () => {
  test('test_escape_closes_only_the_topmost_layer', async () => {
    const closeDrawer = vi.fn()
    const closeConfirm = vi.fn()
    const { unmount } = mount(
      <>
        <Drawer open title="D" onClose={closeDrawer}>x</Drawer>
        <Modal open size="sm" title="C" onClose={closeConfirm}>y</Modal>
      </>,
    )
    await key('Escape')
    expect(closeConfirm).toHaveBeenCalledTimes(1)
    expect(closeDrawer).not.toHaveBeenCalled()
    unmount()
  })
})
