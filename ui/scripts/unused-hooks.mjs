// Lists each file under src/api/hooks that nothing under src/ imports (tests of the file itself
// do not count as a reader). Exits 1 when the list is not empty.
import { readdirSync, readFileSync, statSync } from 'node:fs'
import { basename, join } from 'node:path'

const SRC = 'src'
const HOOKS = join(SRC, 'api', 'hooks')

// Kept although nothing reads them yet. ADR-0069 section 7: the benchmark and stack hooks stay
// for the operator surfaces that return after the 2.0 switchboard lands.
const KEEP = new Set(['useBench', 'useBenchmarks', 'useStacks', 'useStack'])

function walk(dir) {
  return readdirSync(dir).flatMap((n) => {
    const p = join(dir, n)
    return statSync(p).isDirectory() ? walk(p) : [p]
  })
}

const files = walk(SRC).filter((f) => /\.(ts|tsx)$/.test(f))
const hooks = readdirSync(HOOKS).filter((n) => /\.(ts|tsx)$/.test(n) && !/\.test\./.test(n) && statSync(join(HOOKS, n)).isFile())
const isTest = (f) => f.includes('__tests__') || /\.test\.(ts|tsx)$/.test(f)
const texts = new Map(files.map((f) => [f, readFileSync(f, 'utf8')]))

const unused = hooks.filter((h) => {
  const stem = basename(h).replace(/\.(ts|tsx)$/, '')
  if (KEEP.has(stem)) return false
  const re = new RegExp(`(['"/])${stem}['"]`)
  for (const [f, text] of texts) {
    if (f === join(HOOKS, h) || isTest(f)) continue
    if (re.test(text)) return false
  }
  return true
})

for (const h of unused) console.log(join(HOOKS, h))
process.exit(unused.length ? 1 : 0)
