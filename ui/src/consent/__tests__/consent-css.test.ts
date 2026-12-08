import { readFileSync } from 'node:fs'
import { join } from 'node:path'
import { describe, expect, test } from 'vitest'

const CSS = readFileSync(join(__dirname, '..', 'consent.css'), 'utf8')

describe('consent.css', () => {
  test('test_consent_css_imports_only_tokens_and_shared_css', () => {
    const imports = [...CSS.matchAll(/@import\s+'([^']+)'/g)].map((m) => m[1])
    expect(imports.length).toBeGreaterThan(0)
    for (const i of imports) expect(i).toMatch(/^\.\.\/ui\/[A-Za-z]+\.css$/)
    expect(imports).toContain('../ui/tokens.css')
  })
})
