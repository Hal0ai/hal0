import { readFileSync, readdirSync } from 'node:fs'
import { join } from 'node:path'
import { describe, expect, test } from 'vitest'
import { SRC, isTestPath, rel, walk } from '../../src/ui/__tests__/lint-rules'

const specsDir = join(__dirname, 'specs')
const specs = readdirSync(specsDir).filter((f) => f.endsWith('.spec.ts'))
const specText = specs.map((f) => readFileSync(join(specsDir, f), 'utf8')).join('\n')

describe('e2e coverage', () => {
  test('test_every_list_id_is_checked_by_a_spec', () => {
    const ids = new Set<string>()
    for (const f of walk(SRC, ['.tsx']).filter((p) => !isTestPath(p) && !p.includes('/src/ui/'))) {
      for (const m of readFileSync(f, 'utf8').matchAll(/<ListGrid[^>]*\sid="([\w-]+)"/g)) ids.add(`${m[1]}  (${rel(f)})`)
    }
    const missing = [...ids].filter((entry) => !new RegExp(`expectAlignedList\\(\\s*page\\s*,\\s*['"]${entry.split('  ')[0]}['"]`).test(specText))
    expect(missing).toEqual([])
  })

  test('test_every_area_spec_calls_expectCleanText', () => {
    const areas = ['chat', 'agents', 'slots', 'image', 'memory', 'activity', 'settings']
    const missing = areas.filter((a) => !/expectCleanText\(/.test(readFileSync(join(specsDir, `${a}.spec.ts`), 'utf8')))
    expect(missing).toEqual([])
  })
})
