// @vitest-environment happy-dom
import { describe, expect, test } from 'vitest'
import { mount } from '../../../test/mount'
import { Markdown } from '../knowledge/Markdown'

describe('markdown drawn from engine text', () => {
  test('test_a_script_tag_shows_as_characters_and_builds_no_element', () => {
    const m = mount(<Markdown text={'<script>window.__x = 1</script> and <img src=x onerror=alert(1)>'} />)
    expect(m.all('script')).toHaveLength(0)
    expect(m.all('img')).toHaveLength(0)
    expect(m.text()).toContain('<script>window.__x = 1</script>')
    m.unmount()
  })

  test('test_a_javascript_link_is_text_not_a_link', () => {
    const m = mount(<Markdown text={'[click](javascript:alert(1)) and [data](data:text/html,x)'} />)
    expect(m.all('a')).toHaveLength(0)
    expect(m.container.innerHTML).not.toContain('javascript:alert(1)"')
    m.unmount()
  })

  test('test_an_https_link_opens_in_a_new_tab_without_a_referrer', () => {
    const m = mount(<Markdown text="[docs](https://example.com/docs)" />)
    const a = m.q('a') as HTMLAnchorElement
    expect(a.getAttribute('href')).toBe('https://example.com/docs')
    expect(a.getAttribute('target')).toBe('_blank')
    expect(a.getAttribute('rel')).toContain('noreferrer')
    m.unmount()
  })

  test('test_an_image_is_never_loaded', () => {
    const m = mount(<Markdown text="![tracker](https://evil.test/p.png)" />)
    expect(m.all('img')).toHaveLength(0)
    m.unmount()
  })

  test('test_headings_start_one_level_under_the_title_and_lists_are_lists', () => {
    const m = mount(<Markdown text={'# One\n\n## Two\n\n### Three\n\n#### Four\n\n- a\n- b\n\n1. c'} />)
    expect(m.all('h4')).toHaveLength(2)
    expect(m.all('h5')).toHaveLength(1)
    expect(m.all('h6')).toHaveLength(1)
    expect(m.all('ul li')).toHaveLength(2)
    expect(m.all('ol li')).toHaveLength(1)
    m.unmount()
  })

  test('test_a_table_is_drawn_with_roles_and_never_as_a_table_element', () => {
    const m = mount(<Markdown text={'| a | b |\n| - | - |\n| 1 | <script>x</script> |'} />)
    expect(m.all('table')).toHaveLength(0)
    expect(m.all('[role=columnheader]')).toHaveLength(2)
    expect(m.all('[role=cell]')).toHaveLength(2)
    expect(m.all('script')).toHaveLength(0)
    m.unmount()
  })
})
