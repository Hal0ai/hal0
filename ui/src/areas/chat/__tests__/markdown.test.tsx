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

  test('test_markdown_table_with_alignment', () => {
    const m = mount(<Markdown text={'| Name | Size | Note |\n|:--|--:|:-:|\n| a | 1 | `x\\|y` |\n| b | 22 |'} />)
    expect(m.all('th')).toHaveLength(3)
    expect(m.all('tbody tr')).toHaveLength(2)
    expect(m.all('th')[1].getAttribute('align')).toBe('right')
    expect(m.all('th')[2].getAttribute('align')).toBe('center')
    expect(m.all('tbody tr')[1].querySelectorAll('td')).toHaveLength(3) // a short row is padded
    expect(m.q('.chat-table-wrap')).toBeTruthy()
    m.unmount()
  })

  test('test_markdown_table_with_500_columns_renders', () => {
    const head = Array.from({ length: 500 }, (_, i) => `h${i}`)
    const text = `|${head.join('|')}|\n|${head.map(() => '-').join('|')}|\n|${head.map((_, i) => i).join('|')}|`
    const m = mount(<Markdown text={text} />)
    expect(m.all('th')).toHaveLength(500)
    expect(m.all('td')).toHaveLength(500)
    m.unmount()
  })

  test('test_markdown_half_received_table_does_not_throw', () => {
    const full = '| a | b |\n|---|---|\n| 1 | 2 |\n| 3 | 4 |'
    for (let n = 0; n <= full.length; n++) {
      const m = mount(<Markdown text={full.slice(0, n)} />)
      m.unmount()
    }
  })

  test('test_markdown_lists_nested_ordered_and_tasks', () => {
    const m = mount(<Markdown text={'- one\n  - inner\n  - inner two\n- two\n\n3. third\n4. fourth\n\n- [x] done\n- [ ] open'} />)
    expect(m.all('ul')).toHaveLength(3)
    expect(m.q('ul ul').querySelectorAll('li')).toHaveLength(2)
    expect(m.q('ol').getAttribute('start')).toBe('3')
    const boxes = m.all('input[type=checkbox]') as HTMLInputElement[]
    expect(boxes.map((b) => b.checked)).toEqual([true, false])
    m.unmount()
  })

  test('test_markdown_headings_quote_rule_strike_breaks', () => {
    const m = mount(<Markdown text={'## Title\n\n> quoted\n\n---\n\n~~gone~~ and **bold** and *it*\nnext line'} />)
    expect(m.q('[role=heading]').textContent).toBe('Title')
    expect(m.q('blockquote').textContent).toBe('quoted')
    expect(m.all('hr')).toHaveLength(1)
    expect(m.q('s').textContent).toBe('gone')
    expect(m.q('em').textContent).toBe('it')
    expect(m.all('br')).toHaveLength(1)
    m.unmount()
  })

  test('test_markdown_code_block_has_language_and_copy', () => {
    const m = mount(<Markdown text={'```bash\nhal0 status\n```'} />)
    expect(m.q('.chat-codelang').textContent).toBe('bash')
    expect(m.q('.chat-code').textContent).toBe('hal0 status')
    expect(m.all('button')).toHaveLength(1)
    m.unmount()
  })

  test('test_markdown_callouts', () => {
    const m = mount(<Markdown text={'> [!WARNING]\n> The slot restarts.\n\n> [!NOTE]\n> Fine.'} />)
    expect(m.all('.chat-callout')).toHaveLength(2)
    expect(m.q('.chat-callout-warning').textContent).toContain('The slot restarts.')
    expect(m.q('.chat-callout-warning svg')).toBeTruthy()
    m.unmount()
  })

  test('test_markdown_callout_marker_with_text_on_same_line', () => {
    const text = '> [!WARNING] The backup location `/backup/` must have write permissions; otherwise the copy will fail silently.'
    const m = mount(<Markdown text={text} />)
    expect(m.all('.chat-callout-warning')).toHaveLength(1)
    expect(m.q('.chat-callout-warning').textContent).toContain('must have write permissions')
    expect(m.q('.chat-callout-warning').textContent).not.toContain('[!WARNING]')
    expect(m.q('.chat-callout-warning code').textContent).toBe('/backup/')
    m.unmount()
  })

  test('test_markdown_html_allow_list', () => {
    const text = [
      'a <b>bold</b> <kbd>Ctrl</kbd> x<sub>2</sub> <u>under</u><br>after',
      '',
      '<details open>',
      '<summary>More</summary>',
      '',
      'inner **text**',
      '</details>',
      '',
      '<table><thead><tr><th align="right" onclick="x()">H</th></tr></thead><tbody><tr><td colspan="2">C</td></tr></tbody></table>',
    ].join('\n')
    const m = mount(<Markdown text={text} />)
    expect(m.q('b').textContent).toBe('bold')
    expect(m.q('kbd').textContent).toBe('Ctrl')
    expect(m.q('sub').textContent).toBe('2')
    expect(m.q('details').hasAttribute('open')).toBe(true)
    expect(m.q('summary').textContent).toBe('More')
    expect(m.q('details strong').textContent).toBe('text')
    expect(m.q('th').getAttribute('align')).toBe('right')
    expect(m.q('th').hasAttribute('onclick')).toBe(false)
    expect(m.q('td').getAttribute('colspan')).toBe('2')
    m.unmount()
  })

  test('test_markdown_hostile_html_is_plain_text', () => {
    const text = [
      '<script>alert(1)</script>',
      '<img src=x onerror="alert(1)">',
      '<iframe src="javascript:alert(1)"></iframe>',
      '<a href="javascript:alert(1)" onclick="x()">click</a>',
      '<b onclick="alert(1)" style="x">styled</b>',
      '<details onclick="alert(1)" open="javascript:1"><summary onmouseover="x()">s</summary>t</details>',
      '[x](javascript:alert(1)) [y](data:text/html,hi) [z](vbscript:x)',
      '<table onclick="x()"><tr onload="y()"><td style="a" class="b">c</td></tr></table>',
    ].join('\n\n')
    const m = mount(<Markdown text={text} />)
    for (const tag of ['script', 'img', 'iframe', 'a', 'style', 'object', 'embed', 'form']) expect(m.all(tag)).toHaveLength(0)
    expect(m.text()).toContain('<script>alert(1)</script>')
    expect(m.text()).toContain('<img src=x onerror="alert(1)">')
    expect(m.text()).toContain('<iframe src="javascript:alert(1)"></iframe>')
    expect(m.text()).toContain('[y](data:text/html,hi)')
    const attrs = Array.from(m.q('.chat-prose').querySelectorAll('*')).flatMap((el) => Array.from(el.attributes).map((a) => `${el.tagName.toLowerCase()}.${a.name}`))
    expect(attrs.filter((a) => /\.(on|style|href|src)/.test(a))).toEqual([])
    expect(m.all('td')[0].hasAttribute('class')).toBe(false)
    m.unmount()
  })

  test('test_markdown_unknown_and_unclosed_tags_stay_text', () => {
    const m = mount(<Markdown text={'<foo>bar</foo> and <b>never closed\n\n<details><summary>s</summary>open end'} />)
    expect(m.text()).toContain('<foo>bar</foo>')
    expect(m.text()).toContain('<b>never closed')
    expect(m.q('details')).toBeTruthy()
    m.unmount()
  })

  test('test_markdown_loose_tables_become_tables', () => {
    const tabs = mount(<Markdown text={'Name\tSize\na\t1\nb\t2'} />)
    expect(tabs.all('tbody tr')).toHaveLength(2)
    tabs.unmount()
    const pipes = mount(<Markdown text={'| Name | Size |\n| a | 1 |\n| b | 2 |'} />)
    expect(pipes.all('th')).toHaveLength(2)
    expect(pipes.all('tbody tr')).toHaveLength(2)
    pipes.unmount()
    const spaced = mount(<Markdown text={'Name   Size\na      1\nb      2'} />)
    expect(spaced.all('th')).toHaveLength(2)
    spaced.unmount()
    const prose = mount(<Markdown text={'Just a sentence.\nAnd another one here.'} />)
    expect(prose.all('table')).toHaveLength(0)
    prose.unmount()
    const fenced = mount(<Markdown text={'```\nName\tSize\na\t1\n```'} />)
    expect(fenced.all('table')).toHaveLength(0)
    fenced.unmount()
  })
})
