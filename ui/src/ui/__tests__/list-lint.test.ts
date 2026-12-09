import { readFileSync } from 'node:fs'
import { join, sep } from 'node:path'
import { describe, expect, test } from 'vitest'
import { SHARED_CLASSES } from '..'
import { SRC, isTestPath, rel, walk } from './lint-rules'

// 1.x paths stay out of scope until Task F9 deletes them.
const legacy = (p: string) => /[\\/]src[\\/]dash$/.test(p) || /dashboard\.css$/.test(p) || /mockFixtures[^\\/]*$/.test(p)
const inSharedUi = (p: string) => p.split(sep).join('/').includes('/src/ui/')

// The chat renderer turns a table the agent wrote into a table; it is not an app list.
const CHAT_RENDERER = 'src/areas/chat/Markdown.tsx'

const tsx = () => walk(SRC, ['.tsx', '.ts'], legacy).filter((f) => !isTestPath(f))
const css = () => walk(SRC, ['.css'], legacy)

/** Header strings that may hold more than one word, each with its reason. */
export const HEADER_EXCEPTIONS: Record<string, string> = {}

describe('list lint', () => {
  test('test_no_table_elements_under_src', () => {
    const offenders = tsx().filter((f) => !rel(f).endsWith(CHAT_RENDERER)).flatMap((f) =>
      readFileSync(f, 'utf8').split('\n').flatMap((l, i) => (/<(table|thead|tbody|tr|td|th)[\s>]/.test(l) ? [`${rel(f)}:${i + 1}`] : [])),
    )
    expect(offenders).toEqual([])
  })

  test('test_no_grid_templates_outside_shared_ui', () => {
    const offenders = css()
      .filter((f) => !inSharedUi(f))
      .flatMap((f) => readFileSync(f, 'utf8').split('\n').flatMap((l, i) => (/grid-template-(columns|areas)/.test(l) ? [`${rel(f)}:${i + 1}`] : [])))
    // Shell-level layout grids live in app.css; lists never do.
    expect(offenders.filter((o) => !o.includes('src/app/'))).toEqual([])
  })

  test('test_shared_classes_not_restyled_outside_ui', () => {
    const re = new RegExp(`\\.(${SHARED_CLASSES.join('|')})(?![\\w-])`)
    const offenders = css()
      .filter((f) => !inSharedUi(f))
      .flatMap((f) => readFileSync(f, 'utf8').split('\n').flatMap((l, i) => (re.test(l) ? [`${rel(f)}:${i + 1}`] : [])))
    expect(offenders).toEqual([])
  })

  test('test_every_list_id_has_column_tokens', () => {
    const tokens = readFileSync(join(SRC, 'ui', 'tokens.css'), 'utf8')
    const missing: string[] = []
    for (const f of tsx().filter((p) => !inSharedUi(p))) {
      for (const m of readFileSync(f, 'utf8').matchAll(/<ListGrid[^>]*\sid="([\w-]+)"/g)) {
        for (const t of [`--cols-${m[1]}:`, `--cols-${m[1]}-phone:`]) if (!tokens.includes(t)) missing.push(`${rel(f)}: ${t}`)
      }
    }
    expect(missing).toEqual([])
  })

  test('test_headers_are_one_word', () => {
    const offenders: string[] = []
    for (const f of tsx().filter((p) => !inSharedUi(p))) {
      readFileSync(f, 'utf8').split('\n').forEach((l, i) => {
        const m = l.match(/\bheader:\s*['"`]([^'"`]*)['"`]/)
        if (m && /\s/.test(m[1].trim()) && !(m[1] in HEADER_EXCEPTIONS)) offenders.push(`${rel(f)}:${i + 1}: ${m[1]}`)
      })
    }
    expect(offenders).toEqual([])
  })
})
