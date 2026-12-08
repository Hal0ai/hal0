import { readdirSync, readFileSync, statSync } from 'node:fs'
import { basename, join } from 'node:path'
import { expect, test } from 'vitest'

const SRC = join(__dirname, '..', '..')

function walk(dir: string): string[] {
  return readdirSync(dir).flatMap((name) => {
    const p = join(dir, name)
    return statSync(p).isDirectory() ? walk(p) : [p]
  })
}

// A stylesheet nothing imports never reaches the page: the area renders as bare markup while every
// unit and browser test still passes, because none of them looks at layout.
test('test_every_stylesheet_is_imported', () => {
  const files = walk(SRC)
  // A page served on its own (the consent page) links its sheet from html.
  const code = files.filter((f) => /\.(ts|tsx|html)$/.test(f) && !f.includes('__tests__')).map((f) => readFileSync(f, 'utf8')).join('\n')
  const orphans = files.filter((f) => f.endsWith('.css')).filter((f) => !code.includes(`/${basename(f)}'`) && !code.includes(`${basename(f)}"`))
  expect(orphans.map((f) => f.slice(SRC.length + 1))).toEqual([])
})
