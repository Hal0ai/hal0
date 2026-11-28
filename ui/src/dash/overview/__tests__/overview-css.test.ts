// The all-clear line is styled by its state (#4134): only `known` may wear the clear state's
// green. happy-dom does not apply a stylesheet, so this reads the rules themselves.
// @ts-expect-error The app's tsconfig carries no Node types on purpose; this test runs in Node.
import { readFileSync } from 'node:fs'
import { describe, expect, it } from 'vitest'

const css: string = readFileSync(new URL('../overview.css', import.meta.url), 'utf8')
const colourOf = (selector: string) => {
  const at = css.indexOf(selector + ' {')
  expect(at, `no rule for ${selector}`).toBeGreaterThanOrEqual(0)
  return /color:\s*([^;]+);/.exec(css.slice(at, css.indexOf('}', at)))![1].trim()
}

describe('.ov-inbox-clear lead colour', () => {
  it('is the ok colour by default, for the known state', () =>
    expect(colourOf('.ov-inbox-clear b')).toBe('var(--ok)'))
  it.each(['checking', 'unknown'])('is not the ok colour while %s', (state) => {
    const colour = colourOf(`.ov-inbox-clear[data-state="${state}"] b`)
    expect(colour).not.toBe('var(--ok)')
    expect(colour).toMatch(/^var\(--[a-z0-9-]+\)$/)
  })
  it('the state rules come after the default, so they win at equal weight or more', () =>
    expect(css.indexOf('.ov-inbox-clear[data-state="unknown"] b')).toBeGreaterThan(css.indexOf('.ov-inbox-clear b {')))
})
