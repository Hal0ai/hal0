import { readFileSync } from 'node:fs'
import { join } from 'node:path'
import { describe, expect, test } from 'vitest'
import { SRC, isTestPath, rel, walk } from './lint-rules'

// The verbs in src/ui/ACTIONS.md. A row, table or drawer shows these as an icon, never as a
// text button. Dialog footers (confirm, submit) are exempt: they use the default button size.
const VERBS = ['start', 'stop', 'load', 'unload', 'restart', 'pull', 'download', 'edit', 'rename', 'delete', 'remove', 'export', 'import', 'logs', 'swap', 'repair', 'fix', 'copy']
const VERB_TEXT = new RegExp(`COPY\\.action\\.(${VERBS.join('|')})\\b`)

export function textVerbButtons(src: string, file: string): string[] {
  const out: string[] = []
  for (const m of src.matchAll(/<Button\b((?:=>|[^>])*)>([\s\S]*?)<\/Button>/g)) {
    if (!/size="sm"/.test(m[1])) continue
    if (!VERB_TEXT.test(m[2])) continue
    out.push(`${file}:${src.slice(0, m.index).split('\n').length} text button for ${m[2].trim()}`)
  }
  return out
}

describe('action icons', () => {
  test('test_no_row_button_shows_an_action_verb_as_text', () => {
    const files = walk(join(SRC, 'areas'), ['.tsx'], isTestPath)
    expect(files.flatMap((f) => textVerbButtons(readFileSync(f, 'utf8'), rel(f)))).toEqual([])
  })
  test('test_the_rule_catches_a_text_verb_button', () => {
    expect(textVerbButtons('<Button variant="ghost" size="sm" onClick={f}>{COPY.action.delete}</Button>', 'x.tsx')).toHaveLength(1)
    expect(textVerbButtons('<Button variant="primary" onClick={f}>{COPY.action.delete}</Button>', 'x.tsx')).toHaveLength(0)
    expect(textVerbButtons('<IconButton icon="trash" label={COPY.action.delete} />', 'x.tsx')).toHaveLength(0)
  })
})

describe('disabled buttons', () => {
  test('test_a_disabled_button_drops_its_variant_colour', () => {
    const css = readFileSync(join(SRC, 'ui', 'Button.css'), 'utf8')
    const rule = css.match(/\.u-btn:disabled\s*\{([^}]*)\}/)?.[1] ?? ''
    expect(rule).toMatch(/background:/)
    expect(rule).toMatch(/color:/)
  })
})

export function tiplessButtons(src: string, file: string): string[] {
  const out: string[] = []
  for (const m of src.matchAll(/<button\b((?:=>|[^>])*)>/g)) {
    if (/aria-label=/.test(m[1]) && !/data-tip=/.test(m[1])) out.push(`${file}:${src.slice(0, m.index).split('\n').length} button has aria-label but no data-tip`)
  }
  return out
}

describe('icon button tips', () => {
  test('test_every_labelled_native_button_has_a_tooltip', () => {
    const files = walk(join(SRC, 'areas'), ['.tsx'], isTestPath)
    expect(files.flatMap((f) => tiplessButtons(readFileSync(f, 'utf8'), rel(f)))).toEqual([])
  })
  test('test_the_rule_catches_a_tipless_button', () => {
    expect(tiplessButtons('<button type="button" aria-label={x}>', 'x.tsx')).toHaveLength(1)
    expect(tiplessButtons('<button type="button" aria-label={x} data-tip={x}>', 'x.tsx')).toHaveLength(0)
  })
})
