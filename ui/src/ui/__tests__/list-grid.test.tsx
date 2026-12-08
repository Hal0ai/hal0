// @vitest-environment happy-dom
import { act } from 'react'
import { describe, expect, test, vi } from 'vitest'
import { mount } from '../../test/mount'
import { ListGrid, type Column } from '../ListGrid'

interface Row { id: string; name: string; n: number }
const cols: Column<Row>[] = [
  { key: 'name', header: 'Name', kind: 'text', cell: (r) => r.name, tip: (r) => r.name, phone: 'line' },
  { key: 'n', header: 'Count', kind: 'num', cell: (r) => String(r.n), phone: 'line' },
]
const rows: Row[] = [{ id: 'a', name: 'alpha', n: 1 }, { id: 'b', name: 'beta', n: 22 }]
const grid = (extra: Partial<Parameters<typeof ListGrid<Row>>[0]> = {}) => (
  <ListGrid<Row> id="demo" columns={cols} groups={[{ key: 'g1', label: 'One', rows: [rows[0]] }, { key: 'g2', rows: [rows[1]] }]} rowKey={(r) => r.id} empty={<span>none</span>} {...extra} />
)

describe('ListGrid', () => {
  test('test_rows_and_groups_share_one_template', () => {
    const m = mount(grid())
    expect(m.q('.u-list').getAttribute('style')).toContain('--cols-demo')
    expect(m.all('[role=row]').length).toBe(1 + 1 + 2) // head, group label, two rows
    expect(m.all('.u-list-row[data-list=demo]').length).toBe(3)
    m.unmount()
  })
  test('test_num_cells_are_end_aligned_tabular', () => {
    const m = mount(grid())
    for (const c of m.all('[data-kind=num][role=cell]')) expect(c.className).toContain('u-list-num')
    m.unmount()
  })
  test('test_long_cell_gets_ellipsis_and_tip', () => {
    const long = 'x'.repeat(200)
    const m = mount(grid({ groups: [{ key: 'g', rows: [{ id: 'l', name: long, n: 0 }] }] }))
    const cell = m.q('[data-col=name][role=cell]')
    expect(cell.className).toContain('u-list-trunc')
    expect(cell.getAttribute('data-tip')).toBe(long)
    m.unmount()
  })
  test('test_zero_rows_renders_empty_slot', () => {
    const m = mount(grid({ groups: [] }))
    expect(m.text()).toBe('none')
    m.unmount()
  })
  test('test_row_click_and_keyboard_enter', async () => {
    const onRowClick = vi.fn()
    const m = mount(grid({ onRowClick }))
    const row = m.all('.u-list-click')[0]
    await m.click('.u-list-click')
    await act(async () => {
      row.dispatchEvent(new KeyboardEvent('keydown', { key: 'Enter', bubbles: true }))
    })
    expect(onRowClick).toHaveBeenCalledTimes(2)
    m.unmount()
  })
  test('test_mark_column_is_first_when_present', () => {
    const bad: Column<Row>[] = [cols[0], { key: 's', header: '', kind: 'mark', cell: () => null, phone: 'line' }]
    expect(() => mount(grid({ columns: bad }))).toThrow(/mark column must be first/)
  })
})
