import { readFileSync } from 'node:fs'
import { join } from 'node:path'
import { describe, expect, test } from 'vitest'
import { SRC, checkCss, checkTsx, fmt, isTestPath, rel, walk } from './lint-rules'

// 1.x paths are skipped until Task F9 deletes them.
const legacy = (p: string) => /[\\/]src[\\/]dash$/.test(p) || /dashboard\.css$/.test(p) || /mockFixtures[^\\/]*$/.test(p)

describe('token lint', () => {
  test('test_css_outside_tokens_has_no_raw_values', () => {
    const offenders = walk(SRC, ['.css'], legacy)
      .filter((f) => !f.endsWith(join('ui', 'tokens.css')))
      .flatMap((f) => checkCss(readFileSync(f, 'utf8'), rel(f)))
    expect(fmt(offenders)).toEqual([])
  })

  test('test_tsx_has_no_inline_style_or_colour', () => {
    const offenders = walk(SRC, ['.ts', '.tsx'], legacy)
      .filter((f) => !isTestPath(f))
      .flatMap((f) => checkTsx(readFileSync(f, 'utf8'), rel(f)))
    expect(fmt(offenders)).toEqual([])
  })

  test('test_media_queries_come_from_breakpoint_tokens', () => {
    const css = readFileSync(join(SRC, 'ui', 'tokens.css'), 'utf8')
    expect(css).toMatch(/--bp-phone:\s*760px/)
    expect(checkCss('@media (max-width: 760px) {\n}\n', 'x.css')).toEqual([])
    expect(checkCss('@media (max-width: 1100px) {\n}\n', 'x.css')).toEqual([])
    expect(checkCss('@media (prefers-reduced-motion: reduce) {\n}\n', 'x.css')).toEqual([])
    expect(checkCss('@media (max-width: 700px) {\n}\n', 'x.css')).toHaveLength(1)
  })

  test('test_lint_catches_planted_offenders', () => {
    expect(checkCss('a {\n  color:#fff;\n}\n', 'x.css')).toHaveLength(1)
    expect(checkCss('a {\n  gap: 12px;\n}\n', 'x.css')).toHaveLength(1)
    expect(checkCss('a {\n  color: rgba(0, 0, 0, 0.5);\n}\n', 'x.css')).toHaveLength(1)
    expect(checkCss('a {\n  color: white;\n}\n', 'x.css')).toHaveLength(1)
    expect(checkCss('a {\n  transition: opacity 0.2s;\n}\n', 'x.css')).toHaveLength(1)
    expect(checkTsx('<div style={{ width: 10 }} />', 'src/areas/chat/X.tsx')).toHaveLength(1)
    expect(checkTsx('const c = "#fff"', 'src/ui/X.tsx')).toHaveLength(1)
    expect(checkTsx('const c = "rgb(0,0,0)"', 'src/ui/X.tsx')).toHaveLength(1)
    // allowed
    expect(checkCss('a {\n  gap: var(--space-2);\n  margin: 0;\n  flex: 1;\n}\n', 'x.css')).toEqual([])
    expect(checkCss('a {\n  grid-template-columns: 1fr auto;\n  width: 100%;\n  color: currentColor;\n}\n', 'x.css')).toEqual([])
    expect(checkTsx('<i style={{ "--w": pct }} />', 'src/ui/X.tsx')).toEqual([])
    expect(checkTsx('<i style={{ width: 4 }} />', 'src/ui/X.tsx')).toHaveLength(1)
  })

  test('test_inner_html_only_in_the_icon_component', () => {
    const offenders = walk(SRC, ['.tsx', '.ts'], legacy)
      .filter((f) => !isTestPath(f) && !f.endsWith(join('ui', 'Icon.tsx')))
      .filter((f) => readFileSync(f, 'utf8').includes('dangerouslySetInnerHTML'))
      .map(rel)
    expect(offenders).toEqual([])
  })
})
