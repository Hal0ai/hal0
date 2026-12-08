// @vitest-environment happy-dom
import { readFileSync } from 'node:fs'
import { join } from 'node:path'
import { describe, expect, test, vi } from 'vitest'
import { mount } from '../../test/mount'
import { Button, Card, CopyButton, KeyValue, Meter, Segmented, Strip, Switch, Tabs, Unavailable, IconButton } from '..'
import { useToastStore } from '../toastStore'

const flush = () => new Promise((r) => setTimeout(r, 0))

describe('controls', () => {
  test('test_button_pending_is_disabled_and_ignores_click', async () => {
    const onClick = vi.fn()
    const m = mount(<Button variant="primary" pending onClick={onClick}>go</Button>)
    expect((m.q('button') as HTMLButtonElement).disabled).toBe(true)
    await m.click('button')
    expect(onClick).not.toHaveBeenCalled()
    m.unmount()
  })
  test('test_icon_button_has_aria_label_and_tip', () => {
    const m = mount(<IconButton icon="copy" label="Copy key" />)
    expect(m.q('button').getAttribute('aria-label')).toBe('Copy key')
    expect(m.q('button').getAttribute('data-tip')).toBe('Copy key')
    m.unmount()
  })
  test('test_switch_has_role_switch_and_aria_checked', async () => {
    const onChange = vi.fn()
    const m = mount(<Switch checked={false} label="Shared" onChange={onChange} />)
    expect(m.q('[role=switch]').getAttribute('aria-checked')).toBe('false')
    await m.click('[role=switch]')
    expect(onChange).toHaveBeenCalledWith(true)
    m.unmount()
  })
  test('test_segmented_marks_one_pressed', () => {
    const m = mount(<Segmented label="Mode" value="a" options={[{ value: 'a', label: 'A' }, { value: 'b', label: 'B' }]} onChange={() => {}} />)
    expect(m.all('[aria-pressed=true]')).toHaveLength(1)
    m.unmount()
  })
  test('test_tabs_use_tablist_roles_and_show_count', () => {
    const m = mount(<Tabs label="Views" value="a" tabs={[{ value: 'a', label: 'A', count: 3 }, { value: 'b', label: 'B' }]} onChange={() => {}} />)
    expect(m.q('[role=tablist]')).toBeTruthy()
    expect(m.all('[role=tab]')).toHaveLength(2)
    expect(m.q('[aria-selected=true]').textContent).toContain('3')
    m.unmount()
  })
  test('test_keyvalue_copy_calls_clipboard', async () => {
    const writeText = vi.fn().mockResolvedValue(undefined)
    Object.defineProperty(navigator, 'clipboard', { value: { writeText }, configurable: true })
    const m = mount(<KeyValue rows={[{ label: 'Key', value: 'abcd', copy: 'abcd-full' }]} />)
    await m.click('button')
    await flush()
    expect(writeText).toHaveBeenCalledWith('abcd-full')
    m.unmount()
  })
  test('test_copy_button_reports_failure_in_toast', async () => {
    Object.defineProperty(navigator, 'clipboard', { value: { writeText: vi.fn().mockRejectedValue(new Error('no')) }, configurable: true })
    document.execCommand = vi.fn().mockReturnValue(false)
    useToastStore.setState({ items: [] })
    const m = mount(<CopyButton value="x" label="Copy" />)
    await m.click('button')
    await flush()
    expect(useToastStore.getState().items.map((t) => t.text)).toEqual(['Copy failed'])
    m.unmount()
  })
  test('test_strip_empty_shows_empty_text', () => {
    const m = mount(<Strip items={[]} empty="Nothing" />)
    expect(m.text()).toBe('Nothing')
    m.unmount()
  })
  test('test_meter_parts_carry_tips', () => {
    const m = mount(<Meter total={10} parts={[{ key: 'a', value: 4, tone: 'ok', tip: 'four' }, { key: 'b', value: 6, tone: 'warn', tip: 'six' }]} />)
    expect(m.all('[data-tip]').map((e) => e.getAttribute('data-tip'))).toEqual(['four', 'six'])
    m.unmount()
  })
  test('test_unavailable_shows_reason_and_retry', async () => {
    const retry = vi.fn()
    const m = mount(<Unavailable reason="Not built yet" retry={retry} />)
    expect(m.text()).toContain('Not built yet')
    await m.click('button')
    expect(retry).toHaveBeenCalledOnce()
    m.unmount()
  })
  test('test_card_renders_title_and_actions', () => {
    const m = mount(<Card title="T" actions={<span>act</span>}>body</Card>)
    expect(m.text()).toContain('T')
    expect(m.text()).toContain('act')
    m.unmount()
  })
  test('test_icons_use_current_colour', () => {
    const src = readFileSync(join(__dirname, '..', 'icons.tsx'), 'utf8')
    expect(src).not.toMatch(/fill="#|stroke="#/)
  })
})
