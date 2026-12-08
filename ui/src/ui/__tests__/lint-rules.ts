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

// ---- copy rules (Task F7) ----
import type { Copy } from '../copy-type'

export const HEADER_EXCEPTIONS: Record<string, string> = {}
export const STATE_WORDS = ['loaded', 'unloaded', 'loading', 'active', 'ok', 'revoked', 'running', 'queued', 'done', 'failed', 'stopped']

const BANNED: [RegExp, string][] = [
  [/\brecipes?\b/i, 'recipe'],
  [/\brunners?\b/i, 'runner'],
  [/\bHub\b/, 'Hub'],
  [/\bpersonas?\b/i, 'persona'],
  [/\bextensions?\b/i, 'extension'],
  [/\bBrain\b/, 'Brain'],
  [/Used by/, 'Used by'],
  [/Called by/, 'Called by'],
  [/\u2014/, 'em dash'],
  [/\b[A-Z]{4,}\b/, 'word of 4 or more capitals'],
  [/[a-z.]+:[a-z]+/, 'colon notation'],
]

export function bannedIn(value: string): string | null {
  for (const [re, name] of BANNED) if (re.test(value)) return name
  return null
}

const words = (s: string) => s.trim().split(/\s+/).filter(Boolean).length

export function checkCopy(copy: Copy, file: string): Offender[] {
  const out: Offender[] = []
  const add = (group: string, key: string, value: string, rule: string) => out.push({ file, line: 0, value: `${group}.${key}="${value}"`, rule })
  for (const group of ['label', 'header', 'tab', 'action'] as const) {
    for (const [k, v] of Object.entries(copy[group])) {
      if (words(v) > 3 || v.length > 24) add(group, k, v, 'short')
      if (group === 'header' && words(v) > 1 && !(v in HEADER_EXCEPTIONS)) add(group, k, v, 'header-one-word')
    }
  }
  for (const [k, v] of Object.entries(copy.sub ?? {})) if (words(v) > 10 || v.length > 60) add('sub', k, v, 'sub-length')
  for (const [k, v] of Object.entries(copy.section ?? {})) if (words(v) > 3 || v.length > 24) add('section', k, v, 'short')
  for (const [k, v] of Object.entries(copy.tip)) if (v.length > 160) add('tip', k, v, 'tip-length')
  for (const [k, v] of Object.entries(copy.text)) if (typeof v === 'string' && v.length > 90) add('text', k, v, 'text-length')
  for (const group of ['label', 'header', 'tab', 'action', 'tip', 'text', 'sub', 'section'] as const) {
    for (const [k, v] of Object.entries(copy[group] ?? {})) {
      const s = typeof v === 'string' ? v : ''
      const hit = bannedIn(s)
      if (hit) add(group, k, s, `banned:${hit}`)
    }
  }
  return out
}

/** Lines of .tsx with a JSX text node of 3+ letters, or a string-literal label-like prop. */
export function checkJsxText(text: string, file: string): Offender[] {
  const out: Offender[] = []
  stripComments(text).split('\n').forEach((line, i) => {
    const add = (value: string, rule: string) => out.push({ file, line: i + 1, value, rule })
    for (const m of line.matchAll(/>([^<>{}=;&|()]*[A-Za-z]{3,}[^<>{}=;&|()]*)</g)) {
      if (/^\s*$/.test(m[1])) continue
      add(m[1].trim(), 'jsx-text')
    }
    for (const m of line.matchAll(/\b(label|title|placeholder|aria-label|tip)=(['"])([^'"]*[A-Za-z]{2,}[^'"]*)\2/g)) add(m[0], 'literal-prop')
  })
  return out
}

/** `COPY.state.x` may only appear in a `tip=` prop. */
export function checkStateRefs(text: string, file: string): Offender[] {
  const out: Offender[] = []
  text.split('\n').forEach((line, i) => {
    if (/COPY\.state\b/.test(line) && !/\btip=\{/.test(line)) out.push({ file, line: i + 1, value: line.trim(), rule: 'state-word' })
  })
  return out
}
