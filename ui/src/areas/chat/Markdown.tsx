// Model text as React elements. No HTML is ever produced: a tag in the text stays text, and a
// link keeps only the schemes a chat may follow. Everything else is plain text.
import type { ReactNode } from 'react'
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

const INLINE = /(`[^`]+`)|(\*\*[^*]+\*\*)|(\*[^*\n]+\*)|(_[^_\n]+_)|(\[[^\]\n]*\]\([^)\n]*\))/g
const LINK = /^\[([^\]]*)\]\(([^)]*)\)$/

function inline(text: string, key: string): ReactNode[] {
  const out: ReactNode[] = []
  let last = 0
  let i = 0
  INLINE.lastIndex = 0
  let m = INLINE.exec(text)
  while (m) {
    if (m.index > last) out.push(text.slice(last, m.index))
    const token = m[0]
    if (token.startsWith('`')) {
      out.push(<code key={`${key}-i${i++}`}>{token.slice(1, -1)}</code>)
    } else if (token.startsWith('**')) {
      out.push(<strong key={`${key}-i${i++}`}>{token.slice(2, -2)}</strong>)
    } else if (token.startsWith('*') || token.startsWith('_')) {
      out.push(<em key={`${key}-i${i++}`}>{token.slice(1, -1)}</em>)
    } else {
      const link = LINK.exec(token)
      const href = link ? safeHref(link[2]) : null
      if (link && href) {
        out.push(
          <a key={`${key}-i${i++}`} href={href} rel="noreferrer noopener">
            {link[1]}
          </a>,
        )
      } else {
        // A link the reply may not carry stays the text it was written as.
        out.push(token)
      }
    }
    last = m.index + token.length
    m = INLINE.exec(text)
  }
  if (last < text.length) out.push(text.slice(last))
  return out
}

const FENCE = /^\s*```/
const BULLET = /^\s*[-*+]\s+(.*)$/
const NUMBERED = /^\s*\d+[.)]\s+(.*)$/

function blocks(text: string): ReactNode[] {
  const lines = text.split('\n')
  const out: ReactNode[] = []
  let i = 0
  let key = 0
  while (i < lines.length) {
    const line = lines[i]
    if (FENCE.test(line)) {
      const lang = line.replace(/^\s*```/, '').trim()
      const body: string[] = []
      i++
      while (i < lines.length && !FENCE.test(lines[i])) {
        body.push(lines[i])
        i++
      }
      if (i < lines.length) i++ // the closing fence, when there is one
      out.push(
        <pre key={`b${key++}`} className="chat-code" data-lang={lang || undefined}>
          <code>{body.join('\n')}</code>
        </pre>,
      )
      continue
    }
    const bullet = BULLET.exec(line)
    const numbered = NUMBERED.exec(line)
    if (bullet || numbered) {
      const ordered = Boolean(numbered)
      const items: string[] = []
      while (i < lines.length) {
        const m = ordered ? NUMBERED.exec(lines[i]) : BULLET.exec(lines[i])
        if (!m) break
        items.push(m[1])
        i++
      }
      const children = items.map((item, j) => <li key={`b${key}-l${j}`}>{inline(item, `b${key}-l${j}`)}</li>)
      out.push(
        ordered ? (
          <ol key={`b${key++}`} className="chat-list">
            {children}
          </ol>
        ) : (
          <ul key={`b${key++}`} className="chat-list">
            {children}
          </ul>
        ),
      )
      continue
    }
    if (line.trim() === '') {
      i++
      continue
    }
    const paragraph: string[] = []
    while (i < lines.length && lines[i].trim() !== '' && !FENCE.test(lines[i]) && !BULLET.test(lines[i]) && !NUMBERED.test(lines[i])) {
      paragraph.push(lines[i])
      i++
    }
    out.push(
      <p key={`b${key++}`} className="chat-paragraph">
        {inline(paragraph.join(' '), `b${key}`)}
      </p>,
    )
  }
  return out
}

/** The reply text of a turn. */
export function Markdown({ text }: MarkdownProps) {
  return <div className="chat-prose">{blocks(text)}</div>
}
