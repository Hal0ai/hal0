// Source lints for the 2.0 UI rules. The installed `typescript` package exposes
// no parser API, so these are regular expressions over file text, not an AST.
import { readFileSync, readdirSync, statSync } from 'node:fs'
import { join, relative, sep } from 'node:path'

export interface Offender {
  file: string
  line: number
  value: string
  rule: string
}

export const SRC = join(__dirname, '..', '..') // ui/src

const NAMED_COLOURS = [
  'white', 'black', 'red', 'green', 'blue', 'gray', 'grey', 'orange', 'yellow', 'purple',
  'pink', 'brown', 'cyan', 'magenta', 'silver', 'gold', 'navy', 'teal', 'lime', 'maroon',
  'olive', 'aqua', 'fuchsia', 'coral', 'crimson', 'indigo', 'violet', 'salmon', 'tan',
]
const NAMED_RE = new RegExp(`(?<![\\w-])(${NAMED_COLOURS.join('|')})(?![\\w-])`, 'i')
const HEX_RE = /#[0-9a-fA-F]{3,8}\b/
const COLOUR_FN_RE = /\b(rgba?|hsla?|oklch|oklab|lab|lch|color-mix)\(/i
const UNIT_RE = /(?<![\w.#-])-?\d*\.?\d+(px|rem|em|ch|dvh|vh|vw|ms|s|deg)\b/
const MEDIA_RE = /@media\s*([^{]*)\{/g

function readBreakpoints(): string[] {
  const css = readFileSync(join(SRC, 'ui', 'tokens.css'), 'utf8')
  return [...css.matchAll(/--bp-(?:phone|narrow):\s*([^;]+);/g)].map((m) => m[1].trim())
}

function stripComments(text: string): string {
  return text.replace(/\/\*[\s\S]*?\*\//g, (m) => m.replace(/[^\n]/g, ' '))
}

export function checkCss(text: string, file: string): Offender[] {
  const out: Offender[] = []
  const bps = readBreakpoints()
  const allowedMedia = new Set<string>(['(prefers-reduced-motion: reduce)'])
  for (const bp of bps) {
    allowedMedia.add(`(max-width: ${bp})`)
    allowedMedia.add(`(min-width: ${bp})`)
  }
  const clean = stripComments(text)
  const lines = clean.split('\n')
  lines.forEach((raw, i) => {
    const add = (value: string, rule: string) => out.push({ file, line: i + 1, value, rule })
    const mediaOnLine = [...raw.matchAll(MEDIA_RE)]
    for (const m of mediaOnLine) {
      const q = m[1].trim().replace(/\s+/g, ' ').replace(/:\s*/g, ': ')
      if (!allowedMedia.has(q)) add(`@media ${q}`, 'media')
    }
    if (/@media/.test(raw)) return
    // Drop url(), var(...) and string content before looking at values.
    const line = raw
      .replace(/url\([^)]*\)/g, '')
      .replace(/var\([^)]*\)/g, '')
      .replace(/(['"]).*?\1/g, '')
    const colon = line.indexOf(':')
    if (colon < 0) return
    const value = line.slice(colon + 1)
    const decl = line.slice(0, colon).trim()
    if (!/^[-a-z]+$/i.test(decl.split(/\s+/).pop() ?? '')) return // selector line, not a declaration
    const hex = value.match(HEX_RE)
    if (hex) add(hex[0], 'hex')
    const fn = value.match(COLOUR_FN_RE)
    if (fn) add(fn[0], 'colour-function')
    const named = value.match(NAMED_RE)
    if (named && !/^(font-family|content)$/.test(decl)) add(named[0], 'named-colour')
    const unit = value.match(UNIT_RE)
    if (unit) add(unit[0], 'unit')
  })
  return out
}

function isUiShared(file: string): boolean {
  return file.split(sep).join('/').includes('src/ui/')
}

export function checkTsx(text: string, file: string): Offender[] {
  const out: Offender[] = []
  const lines = stripComments(text).split('\n')
  const shared = isUiShared(file)
  lines.forEach((line, i) => {
    const add = (value: string, rule: string) => out.push({ file, line: i + 1, value, rule })
    const hex = line.match(/['"`]#[0-9a-fA-F]{3,8}['"`]/)
    if (hex) add(hex[0], 'hex')
    const fn = line.match(/\brgba?\(/)
    if (fn) add(fn[0], 'rgb')
    const style = line.match(/\bstyle=\{(\{[^}]*\}|[^}]*)\}/)
    if (style) {
      if (!shared) {
        add(style[0], 'inline-style')
      } else {
        const body = style[1]
        const keys = [...body.matchAll(/(?:^\{|,)\s*(\[[^\]]+\]|['"]?[\w-]+['"]?)\s*:/g)].map((m) => m[1])
        const ok = body.startsWith('{') && keys.length > 0 && keys.every((k) => /^\[?['"`]?--/.test(k))
        if (!ok) add(style[0], 'inline-style')
      }
    }
  })
  return out
}

export function walk(dir: string, exts: string[], skip: (path: string) => boolean = () => false): string[] {
  const found: string[] = []
  for (const name of readdirSync(dir)) {
    const full = join(dir, name)
    if (skip(full)) continue
    if (statSync(full).isDirectory()) found.push(...walk(full, exts, skip))
    else if (exts.some((e) => name.endsWith(e))) found.push(full)
  }
  return found
}

export const isTestPath = (p: string): boolean => /__tests__|\.test\.|[\\/]test[\\/]/.test(p)

export function rel(p: string): string {
  return relative(join(SRC, '..'), p)
}

export function fmt(offs: Offender[]): string[] {
  return offs.map((o) => `${o.file}:${o.line}: ${o.value} (${o.rule})`)
}
