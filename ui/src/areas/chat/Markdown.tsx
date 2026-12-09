// Model text as React elements. No HTML string is ever produced or injected: markdown is parsed
// here, a small allow-list of HTML tags is parsed into elements here too, and everything else (an
// unknown tag, a script, a tag with an event attribute that is not on the list) stays visible text.
// A link keeps only the schemes a chat may follow. Half-received text (an open fence, a table with
// no separator yet, an unclosed tag) renders as far as it goes and never throws.
import { Fragment, type ReactNode } from 'react'
import { CopyButton, Icon } from '../../ui'
import type { IconName } from '../../ui/icons'
import { COPY } from './copy'
import './Markdown.css'

/** The only schemes a link in a reply may carry. */
const SAFE_SCHEMES = ['http:', 'https:', 'mailto:']

export interface MarkdownProps {
  text: string
}

/** The scheme of a link, or null when the link is not one a reply may carry. */
export function safeHref(url: string): string | null {
  const trimmed = url.trim()
  const colon = trimmed.indexOf(':')
  const slash = trimmed.indexOf('/')
  if (colon === -1) return trimmed // a relative link has no scheme
  if (slash !== -1 && slash < colon) return trimmed // a host and a path, not a scheme
  const scheme = `${trimmed.slice(0, colon).toLowerCase()}:`
  return SAFE_SCHEMES.includes(scheme) ? trimmed : null
}

// ---- inline ------------------------------------------------------------------------------------

/** Inline tags a reply may write as HTML; their attributes are always dropped. */
const INLINE_TAGS = ['b', 'i', 'u', 's', 'em', 'strong', 'code', 'kbd', 'sub', 'sup'] as const
const INLINE_TAG = INLINE_TAGS.join('|')

const INLINE_SOURCE = new RegExp(
  [
    '`[^`\\n]+`', // code
    '\\*\\*[^*\\n]+\\*\\*', // bold
    '__[^_\\n]+__', // bold
    '~~[^~\\n]+~~', // strikethrough
    '\\*[^*\\s][^*\\n]*\\*', // italic
    '(?<![A-Za-z0-9])_[^_\\s][^_\\n]*_(?![A-Za-z0-9])', // italic
    '\\[[^\\]\\n]+\\]\\([^)\\s]+\\)', // link
    `<(?:${INLINE_TAG})(?:\\s[^<>]*)?>[\\s\\S]*?</(?:${INLINE_TAG})\\s*>`, // html pair
    '<br\\s*/?>', // html break
  ].join('|'),
  'g',
)
const LINK = /^\[([^\]]+)\]\(([^)\s]+)\)$/
const HTML_PAIR = new RegExp(`^<(${INLINE_TAG})(?:\\s[^<>]*)?>([\\s\\S]*?)</\\1\\s*>$`)

function inline(text: string, key: string): ReactNode[] {
  const out: ReactNode[] = []
  let last = 0
  let i = 0
  const re = new RegExp(INLINE_SOURCE) // its own cursor: this function calls itself for nested spans
  let m = re.exec(text)
  while (m) {
    if (m.index > last) out.push(text.slice(last, m.index))
    const token = m[0]
    const k = `${key}-i${i++}`
    const pair = HTML_PAIR.exec(token)
    const link = LINK.exec(token)
    if (token.startsWith('`')) {
      out.push(<code key={k}>{token.slice(1, -1)}</code>)
    } else if (token.startsWith('**') || token.startsWith('__')) {
      out.push(<strong key={k}>{inline(token.slice(2, -2), k)}</strong>)
    } else if (token.startsWith('~~')) {
      out.push(<s key={k}>{inline(token.slice(2, -2), k)}</s>)
    } else if (token.startsWith('*') || token.startsWith('_')) {
      out.push(<em key={k}>{inline(token.slice(1, -1), k)}</em>)
    } else if (link) {
      const href = safeHref(link[2])
      out.push(
        href === null ? (
          token
        ) : (
          <a key={k} href={href} target="_blank" rel="noreferrer noopener">
            {link[1]}
          </a>
        ),
      )
    } else if (pair) {
      out.push(htmlInline(pair[1], inline(pair[2], k), k))
    } else if (/^<br/i.test(token)) {
      out.push(<br key={k} />)
    } else {
      out.push(token)
    }
    last = m.index + token.length
    m = re.exec(text)
  }
  if (last < text.length) out.push(text.slice(last))
  return out
}

function htmlInline(tag: string, children: ReactNode[], key: string): ReactNode {
  switch (tag.toLowerCase()) {
    case 'b': return <b key={key}>{children}</b>
    case 'i': return <i key={key}>{children}</i>
    case 'u': return <u key={key}>{children}</u>
    case 's': return <s key={key}>{children}</s>
    case 'em': return <em key={key}>{children}</em>
    case 'strong': return <strong key={key}>{children}</strong>
    case 'code': return <code key={key}>{children}</code>
    case 'kbd': return <kbd key={key}>{children}</kbd>
    case 'sub': return <sub key={key}>{children}</sub>
    default: return <sup key={key}>{children}</sup>
  }
}

// ---- block html (details and tables), parsed to elements, never injected --------------------------

const BLOCK_HTML_START = /^\s*<(details|table)(?:\s[^<>]*)?>/i
const TAG = /<(\/?)([A-Za-z][A-Za-z0-9]*)((?:\s[^<>]*)?)(\/?)>/g
const STRUCTURE = ['table', 'thead', 'tbody', 'tr', 'th', 'td', 'details', 'summary'] as const
type Structure = (typeof STRUCTURE)[number]
const isStructure = (t: string): t is Structure => (STRUCTURE as readonly string[]).includes(t)

interface HtmlNode {
  tag: Structure | null // null is the root of the fragment
  attrs: Record<string, string | boolean>
  kids: (HtmlNode | string)[]
}

/** The attributes that survive: `open` on details; `align`, `colspan`, `rowspan` on cells. */
function keepAttrs(tag: Structure, raw: string): Record<string, string | boolean> {
  const out: Record<string, string | boolean> = {}
  const re = /([A-Za-z-]+)(?:\s*=\s*(?:"([^"]*)"|'([^']*)'|([^\s"'>]+)))?/g
  let m = re.exec(raw)
  while (m) {
    const name = m[1].toLowerCase()
    const value = m[2] ?? m[3] ?? m[4]
    if (tag === 'details' && name === 'open') out.open = true
    else if ((tag === 'td' || tag === 'th') && name === 'align' && value && /^(left|right|center)$/i.test(value)) out.align = value.toLowerCase()
    else if ((tag === 'td' || tag === 'th') && (name === 'colspan' || name === 'rowspan') && value && /^\d{1,3}$/.test(value)) out[name] = value
    m = re.exec(raw)
  }
  return out
}

/** Tags the fragment was written with, paired up. A tag that is unknown or not closed stays text. */
function parseFragment(src: string): HtmlNode {
  const root: HtmlNode = { tag: null, attrs: {}, kids: [] }
  const stack: HtmlNode[] = [root]
  const top = () => stack[stack.length - 1]
  let last = 0
  TAG.lastIndex = 0
  let m = TAG.exec(src)
  while (m) {
    if (m.index > last) top().kids.push(src.slice(last, m.index))
    const name = m[2].toLowerCase()
    if (!isStructure(name)) {
      top().kids.push(m[0]) // an unknown tag is shown as the text it was
    } else if (m[1]) {
      const at = stack.map((n) => n.tag).lastIndexOf(name)
      if (at > 0) stack.length = at // close it, and what it left open
      else top().kids.push(m[0])
    } else {
      const node: HtmlNode = { tag: name, attrs: keepAttrs(name, m[3]), kids: [] }
      top().kids.push(node)
      if (!m[4]) stack.push(node)
    }
    last = m.index + m[0].length
    m = TAG.exec(src)
  }
  if (last < src.length) top().kids.push(src.slice(last))
  return root
}

function renderHtml(node: HtmlNode, key: string): ReactNode {
  const kids = node.kids.map((c, i) => {
    const k = `${key}.${i}`
    if (typeof c !== 'string') return renderHtml(c, k)
    if (node.tag === 'table' || node.tag === 'thead' || node.tag === 'tbody' || node.tag === 'tr') return c.trim() ? c.trim() : null
    if (node.tag === 'summary' || node.tag === 'td' || node.tag === 'th') return <span key={k}>{inline(c.trim(), k)}</span>
    return <div key={k} className="chat-html-text">{blocks(c, k)}</div>
  })
  const attrs = node.attrs
  switch (node.tag) {
    case 'table':
      return (
        <div key={key} className="chat-table-wrap">
          <table className="chat-table">{kids}</table>
        </div>
      )
    case 'thead': return <thead key={key}>{kids}</thead>
    case 'tbody': return <tbody key={key}>{kids}</tbody>
    case 'tr': return <tr key={key}>{kids}</tr>
    case 'th': return <th key={key} align={attrs.align as 'left' | undefined} colSpan={attrs.colspan ? Number(attrs.colspan) : undefined} rowSpan={attrs.rowspan ? Number(attrs.rowspan) : undefined}>{kids}</th>
    case 'td': return <td key={key} align={attrs.align as 'left' | undefined} colSpan={attrs.colspan ? Number(attrs.colspan) : undefined} rowSpan={attrs.rowspan ? Number(attrs.rowspan) : undefined}>{kids}</td>
    case 'details': return <details key={key} className="chat-details" open={attrs.open === true ? true : undefined}>{kids}</details>
    case 'summary': return <summary key={key}>{kids}</summary>
    default: return <Fragment key={key}>{kids}</Fragment>
  }
}

/** Lines from an opening details or table tag to its matching close, or to the end of the text. */
function takeHtmlBlock(lines: string[], start: number, tag: string): number {
  const open = new RegExp(`<${tag}(?:\\s[^<>]*)?>`, 'gi')
  const close = new RegExp(`</${tag}\\s*>`, 'gi')
  let depth = 0
  for (let i = start; i < lines.length; i++) {
    depth += (lines[i].match(open) ?? []).length - (lines[i].match(close) ?? []).length
    if (depth <= 0) return i + 1
  }
  return lines.length
}

// ---- tables ------------------------------------------------------------------------------------

type Align = 'left' | 'right' | 'center' | undefined

function splitRow(line: string): string[] {
  let s = line.trim()
  if (s.startsWith('|')) s = s.slice(1)
  if (s.endsWith('|') && !s.endsWith('\\|')) s = s.slice(0, -1)
  const cells: string[] = []
  let cur = ''
  let tick = false
  for (let i = 0; i < s.length; i++) {
    const ch = s[i]
    if (ch === '\\' && s[i + 1] === '|') {
      cur += '|'
      i++
    } else if (ch === '`') {
      tick = !tick
      cur += ch
    } else if (ch === '|' && !tick) {
      cells.push(cur.trim())
      cur = ''
    } else cur += ch
  }
  cells.push(cur.trim())
  return cells
}

const SEPARATOR = /^\s*\|?\s*:?-+:?\s*(\|\s*:?-+:?\s*)*\|?\s*$/
const isSeparator = (line: string) => line.includes('-') && line.includes('|') && SEPARATOR.test(line)
const isPipeRow = (line: string) => line.includes('|') && line.trim() !== ''

function alignOf(cell: string): Align {
  const l = cell.startsWith(':')
  const r = cell.endsWith(':')
  return l && r ? 'center' : r ? 'right' : l ? 'left' : undefined
}

function tableNode(head: string[], aligns: Align[], rows: string[][], key: string): ReactNode {
  const cols = head.length
  return (
    <div key={key} className="chat-table-wrap">
      <table className="chat-table">
        <thead>
          <tr>
            {head.map((c, j) => (
              <th key={j} align={aligns[j]}>{inline(c, `${key}-h${j}`)}</th>
            ))}
          </tr>
        </thead>
        <tbody>
          {rows.map((r, ri) => (
            <tr key={ri}>
              {Array.from({ length: cols }, (_, j) => (
                <td key={j} align={aligns[j]}>{inline(r[j] ?? '', `${key}-r${ri}c${j}`)}</td>
              ))}
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  )
}

/**
 * Rows a model wrote as a table without the markdown separator line: tab separated rows, pipe rows
 * with no separator, or text aligned in columns with runs of spaces. Returns the cell grid and how
 * many lines it used, or null when the lines are not a table (the same count of two or more cells
 * on every row, and at least two rows; three for aligned text, which is the loosest).
 */
export function looseTable(lines: string[], start: number): { rows: string[][]; used: number } | null {
  const attempt = (split: (l: string) => string[], need: number) => {
    const rows: string[][] = []
    let width = 0
    for (let i = start; i < lines.length && lines[i].trim() !== ''; i++) {
      const cells = split(lines[i])
      if (cells.length < 2) break
      if (rows.length === 0) width = cells.length
      else if (cells.length !== width) break
      rows.push(cells)
    }
    return rows.length >= need ? { rows, used: rows.length } : null
  }
  const first = lines[start]
  if (first.includes('\t')) return attempt((l) => l.split('\t').map((c) => c.trim()), 2)
  if (first.trim().startsWith('|')) return attempt(splitRow, 2)
  if (/\S {2,}\S/.test(first)) return attempt((l) => l.trim().split(/ {2,}/), 3)
  return null
}

// ---- blocks ------------------------------------------------------------------------------------

const FENCE = /^\s*```/
const HEADING = /^(#{1,6})\s+(.*?)\s*#*\s*$/
const RULE = /^\s*([-*_])(\s*\1){2,}\s*$/
const QUOTE = /^\s*>\s?(.*)$/
const LIST = /^(\s*)([-*+]|\d{1,9}[.)])\s+(.*)$/
const CALLOUT = /^\[!(NOTE|TIP|WARNING)\][ \t]*(.*)$/i
const CALLOUT_ICON: Record<string, IconName> = { note: 'info', tip: 'bolt', warning: 'warn' }
const TASK = /^\[( |x|X)\]\s+(.*)$/

const indentOf = (line: string) => line.length - line.trimStart().length

function CodeBlock({ lang, code }: { lang: string; code: string }) {
  return (
    <div className="chat-codebox">
      <div className="chat-codebar">
        <span className="chat-codelang">{lang}</span>
        <CopyButton value={code} label={COPY.label.copyCode} />
      </div>
      <pre className="chat-code" data-lang={lang || undefined}>
        <code>{code}</code>
      </pre>
    </div>
  )
}

function isBlockStart(lines: string[], i: number): boolean {
  const line = lines[i]
  return (
    FENCE.test(line) ||
    HEADING.test(line) ||
    RULE.test(line) ||
    QUOTE.test(line) ||
    LIST.test(line) ||
    BLOCK_HTML_START.test(line) ||
    (isPipeRow(line) && i + 1 < lines.length && isSeparator(lines[i + 1]))
  )
}

function list(lines: string[], start: number, key: string): { node: ReactNode; next: number } {
  const first = LIST.exec(lines[start]) as RegExpExecArray
  const base = first[1].length
  const ordered = /\d/.test(first[2])
  const items: { head: string; rest: string[] }[] = []
  let i = start
  while (i < lines.length) {
    const m = LIST.exec(lines[i])
    if (!m || m[1].length !== base || /\d/.test(m[2]) !== ordered) break
    const item = { head: m[3], rest: [] as string[] }
    i++
    while (i < lines.length) {
      const l = lines[i]
      if (l.trim() === '') {
        // a blank line belongs to the item only when more of the item follows it
        if (i + 1 < lines.length && lines[i + 1].trim() !== '' && indentOf(lines[i + 1]) > base) {
          item.rest.push('')
          i++
          continue
        }
        break
      }
      if (indentOf(l) > base) {
        item.rest.push(l)
        i++
        continue
      }
      break
    }
    items.push(item)
    // one blank line between two items of the same list does not end the list
    if (i + 1 < lines.length && lines[i].trim() === '') {
      const n = LIST.exec(lines[i + 1])
      if (n && n[1].length === base && /\d/.test(n[2]) === ordered) i++
    }
  }
  const rendered = items.map((it, j) => {
    const k = `${key}-l${j}`
    const task = TASK.exec(it.head)
    const body = it.rest.length ? blocks(dedent(it.rest).join('\n'), k) : null
    return (
      <li key={k} className={task ? 'chat-task' : undefined}>
        {task ? <input type="checkbox" checked={task[1] !== ' '} readOnly disabled /> : null}
        <span>{inline(task ? task[2] : it.head, k)}</span>
        {body}
      </li>
    )
  })
  const startNo = ordered ? Number.parseInt(first[2], 10) : undefined
  return {
    next: i,
    node: ordered ? (
      <ol key={key} className="chat-list" start={startNo !== 1 ? startNo : undefined}>
        {rendered}
      </ol>
    ) : (
      <ul key={key} className="chat-list">
        {rendered}
      </ul>
    ),
  }
}

function dedent(lines: string[]): string[] {
  const widths = lines.filter((l) => l.trim() !== '').map(indentOf)
  const cut = widths.length ? Math.min(...widths) : 0
  return lines.map((l) => l.slice(Math.min(cut, indentOf(l))))
}

function blocks(text: string, prefix = 'b'): ReactNode[] {
  const lines = text.split('\n')
  const out: ReactNode[] = []
  let i = 0
  let n = 0
  const key = () => `${prefix}${n++}`
  while (i < lines.length) {
    const line = lines[i]
    if (line.trim() === '') {
      i++
      continue
    }
    if (FENCE.test(line)) {
      const lang = line.replace(/^\s*```/, '').trim().split(/\s+/)[0] ?? ''
      const body: string[] = []
      i++
      while (i < lines.length && !FENCE.test(lines[i])) {
        body.push(lines[i])
        i++
      }
      if (i < lines.length) i++ // the closing fence, when there is one
      out.push(<CodeBlock key={key()} lang={lang} code={body.join('\n')} />)
      continue
    }
    const html = BLOCK_HTML_START.exec(line)
    if (html) {
      const end = takeHtmlBlock(lines, i, html[1].toLowerCase())
      const fragment = lines.slice(i, end).join('\n')
      out.push(renderHtml(parseFragment(fragment), key()))
      i = end
      continue
    }
    const heading = HEADING.exec(line)
    if (heading) {
      const level = heading[1].length
      const k = key()
      out.push(
        <div key={k} role="heading" aria-level={level + 1 > 6 ? 6 : level + 1} className={`chat-h chat-h${level}`}>
          {inline(heading[2], k)}
        </div>,
      )
      i++
      continue
    }
    if (RULE.test(line)) {
      out.push(<hr key={key()} className="chat-rule" />)
      i++
      continue
    }
    if (QUOTE.test(line)) {
      const body: string[] = []
      while (i < lines.length && QUOTE.test(lines[i])) {
        body.push((QUOTE.exec(lines[i]) as RegExpExecArray)[1])
        i++
      }
      const k = key()
      const callout = CALLOUT.exec(body[0] ?? '')
      if (callout) {
        const kind = callout[1].toLowerCase()
        out.push(
          <div key={k} className={`chat-callout chat-callout-${kind}`} role="note" data-kind={kind}>
            <span className="chat-callout-icon">
              <Icon name={CALLOUT_ICON[kind]} />
            </span>
            <div className="chat-callout-body">{blocks([callout[2], ...body.slice(1)].join('\n').replace(/^\n+/, ''), k)}</div>
          </div>,
        )
      } else {
        out.push(
          <blockquote key={k} className="chat-quote">
            {blocks(body.join('\n'), k)}
          </blockquote>,
        )
      }
      continue
    }
    if (LIST.test(line)) {
      const r = list(lines, i, key())
      out.push(r.node)
      i = r.next
      continue
    }
    if (isPipeRow(line) && i + 1 < lines.length && isSeparator(lines[i + 1])) {
      const head = splitRow(line)
      const aligns = splitRow(lines[i + 1]).map(alignOf)
      const rows: string[][] = []
      i += 2
      while (i < lines.length && isPipeRow(lines[i]) && !isBlockStart([lines[i]], 0)) {
        rows.push(splitRow(lines[i]))
        i++
      }
      out.push(tableNode(head, aligns, rows, key()))
      continue
    }
    const loose = looseTable(lines, i)
    if (loose) {
      const [head, ...rows] = loose.rows
      out.push(tableNode(head, [], rows, key()))
      i += loose.used
      continue
    }
    const paragraph: string[] = []
    while (i < lines.length && lines[i].trim() !== '' && (paragraph.length === 0 || !isBlockStart(lines, i))) {
      paragraph.push(lines[i])
      i++
    }
    const k = key()
    const kids: ReactNode[] = []
    paragraph.forEach((p, j) => {
      if (j > 0) kids.push(<br key={`${k}-br${j}`} />)
      kids.push(...inline(p.trim(), `${k}-${j}`))
    })
    out.push(
      <p key={k} className="chat-paragraph">
        {kids}
      </p>,
    )
  }
  return out
}

/** The reply text of a turn. */
export function Markdown({ text }: MarkdownProps) {
  return <div className="chat-prose">{blocks(text)}</div>
}
