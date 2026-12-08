// @vitest-environment happy-dom
import { describe, expect, test } from 'vitest'
import { mount } from '../../../test/mount'
import { Markdown } from '../Markdown'

describe('markdown', () => {
  test('test_markdown_never_emits_html_or_js_links', () => {
    const text = [
      '<script>alert(1)</script>',
      '<img src=x onerror=alert(1)>',
      '[x](javascript:alert(1))',
      '[x](data:text/html,<b>hi</b>)',
    ].join('\n')
    const m = mount(<Markdown text={text} />)
    expect(m.all('script')).toHaveLength(0)
    expect(m.all('img')).toHaveLength(0)
    expect(m.all('a')).toHaveLength(0)
    expect(m.text()).toContain('<script>alert(1)</script>')
    expect(m.text()).toContain('[x](javascript:alert(1))')
    m.unmount()
  })

  test('test_markdown_keeps_the_safe_links', () => {
    const m = mount(<Markdown text={'[hal0](https://hal0.example/docs) and [mail](mailto:box@example)'} />)
    expect(m.all('a')).toHaveLength(2)
    expect(m.q('a').getAttribute('href')).toBe('https://hal0.example/docs')
    m.unmount()
  })

  test('test_markdown_unclosed_fence_renders_as_code', () => {
    const m = mount(<Markdown text={'before\n```js\nconst x = 1\nconst y = 2'} />)
    const code = m.q('.chat-code')
    expect(code.textContent).toContain('const y = 2')
    expect(code.textContent).not.toContain('before')
    m.unmount()
  })

  test('test_markdown_100kb_input_renders', () => {
    const m = mount(<Markdown text={'x'.repeat(100_000)} />)
    expect(m.q('.chat-prose').textContent?.length).toBe(100_000)
    m.unmount()
  })
})
