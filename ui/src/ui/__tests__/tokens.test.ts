import { readFileSync } from 'node:fs'
import { join } from 'node:path'
import { describe, expect, test } from 'vitest'
import { TOKEN_NAMES } from '../tokens'

const css = readFileSync(join(__dirname, '..', 'tokens.css'), 'utf8')
const body = css.replace(/\/\*[\s\S]*?\*\//g, '')

describe('tokens', () => {
  test('test_token_names_match_css', () => {
    const declared = [...body.matchAll(/(--[\w-]+)\s*:/g)]
      .map((m) => m[1].slice(2))
      .filter((n) => !n.startsWith('cols-')) // list column tokens belong to the areas
    expect([...declared].sort()).toEqual([...TOKEN_NAMES].sort())
  })

  test('test_tokens_css_is_one_root_block', () => {
    const blocks = body.match(/[^{}]+\{/g) ?? []
    expect(blocks.map((b: string) => b.replace(/\s*\{$/, '').trim())).toEqual([':root'])
  })
})
