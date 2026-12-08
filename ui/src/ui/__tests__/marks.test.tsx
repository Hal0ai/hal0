// @vitest-environment happy-dom
import { describe, expect, test } from 'vitest'
import { mount } from '../../test/mount'
import { AgentMark, AgentMarks, SlotPill, StateMark } from '..'

describe('marks', () => {
  test('test_state_mark_renders_no_text_and_has_tip', () => {
    const m = mount(<StateMark tone="ok" tip="Loaded" />)
    expect(m.text()).toBe('')
    expect(m.q('[data-tip]').getAttribute('data-tip')).toBe('Loaded')
    m.unmount()
  })
  test('test_state_mark_idle_is_an_empty_circle', () => {
    const m = mount(<StateMark tone="idle" tip="Unloaded" />)
    expect(m.q('.u-mark').className).toContain('u-mark-idle')
    m.unmount()
  })
  test('test_agent_mark_monogram_and_tip', () => {
    const m = mount(<AgentMark name="claude-code" />)
    expect(m.text()).toBe('CC')
    expect(m.q('[data-tip]').getAttribute('data-tip')).toBe('claude-code')
    m.unmount()
  })
  test('test_agent_marks_empty_renders_nothing', () => {
    const m = mount(<AgentMarks names={[]} />)
    expect(m.container.innerHTML).toBe('')
    m.unmount()
  })
  test('test_agent_marks_overflow_count_has_tip_naming_the_rest', () => {
    const m = mount(<AgentMarks names={['a', 'b', 'c', 'd', 'e']} max={3} />)
    const more = m.q('.u-agent-more')
    expect(more.textContent).toBe('+2')
    expect(more.getAttribute('data-tip')).toBe('d, e')
    m.unmount()
  })
  test('test_slot_pill_tip_is_address', () => {
    const m = mount(<SlotPill slot="agent" kind="model" />)
    expect(m.q('[data-tip]').getAttribute('data-tip')).toBe('hal0/agent')
    m.unmount()
  })
})
