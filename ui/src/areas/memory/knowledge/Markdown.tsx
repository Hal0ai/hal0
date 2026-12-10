// The text of a knowledge page or a mental model, drawn from its markdown.
//
// Ported from v1.9.0 ui/src/dash/memory-area/knowledge/Markdown.jsx. The text was written by
// the engine from stored facts, so it is not trusted. It is parsed into blocks
// (markdown-pure.ts) and each block becomes a React element here: no HTML is ever built from
// the text, a tag written in it shows as the characters it is, and only an http(s) address
// becomes a link (opened in a new tab, with no referrer). An image is never loaded.
//
// Headings start one level under the reader's own title (an `h3`), so the page keeps one
// outline: the text's `#` and `##` are `h4`, `###` is `h5`, anything deeper is `h6`.
import './knowledge.css'
import { COPY } from '../copy'
import { inlineText, parseBlocks, type Block, type Inline } from './markdown-pure'

function Runs({ runs }: { runs: Inline[] }) {
  return (
    <>
      {runs.map((run, at) => {
        if (run.t === 'text') return run.v
        if (run.t === 'code') return <code className="mk-code" key={at}>{run.v}</code>
        if (run.t === 'strong') return <strong key={at}><Runs runs={run.c} /></strong>
        if (run.t === 'em') return <em key={at}><Runs runs={run.c} /></em>
        return (
          <a className="mk-link" href={run.href} target="_blank" rel="noreferrer noopener" key={at}>
            <Runs runs={run.c} />
          </a>
        )
      })}
    </>
  )
}

const HEADING_TAG: Record<number, 'h4' | 'h5'> = { 1: 'h4', 2: 'h4', 3: 'h5' }

function Blocks({ blocks }: { blocks: Block[] }) {
  return (
    <>
      {blocks.map((block, at) => {
        switch (block.t) {
          case 'heading': {
            const Tag = HEADING_TAG[block.level] ?? 'h6'
            return <Tag className="mk-h" key={at}><Runs runs={block.c} /></Tag>
          }
          case 'list': {
            const Tag = block.ordered ? 'ol' : 'ul'
            return (
              <Tag className="mk-list" key={at}>
                {block.items.map((item, n) => (
                  <li key={n}>
                    <Runs runs={item.c} />
                    {item.children.length > 0 ? <Blocks blocks={item.children} /> : null}
                  </li>
                ))}
              </Tag>
            )
          }
          case 'code':
            // A long line scrolls inside the block, and the block can be reached to scroll it.
            return <pre className="mk-pre" tabIndex={0} key={at}><code>{block.v}</code></pre>
          case 'quote':
            return <blockquote className="mk-quote" key={at}><Blocks blocks={block.blocks} /></blockquote>
          case 'table':
            // Not a table element: the repo draws tables as lists. Row and cell roles keep the reading order.
            return (
              <div className="mk-table" role="table" aria-label={COPY.text.tableLabel(block.head.map(inlineText).join(', '))} tabIndex={0} key={at}>
                <div className="mk-tr" role="row">
                  {block.head.map((cell, n) => <div className="mk-th" role="columnheader" key={n}><Runs runs={cell} /></div>)}
                </div>
                {block.rows.map((row, r) => (
                  <div className="mk-tr" role="row" key={r}>
                    {row.map((cell, n) => <div className="mk-td" role="cell" key={n}><Runs runs={cell} /></div>)}
                  </div>
                ))}
              </div>
            )
          case 'rule':
            return <hr className="mk-rule" key={at} />
          default:
            return <p className="mk-p" key={at}><Runs runs={block.c} /></p>
        }
      })}
    </>
  )
}

/** `text` is markdown. */
export function Markdown({ text }: { text: string }) {
  return (
    <div className="mk">
      <Blocks blocks={parseBlocks(text)} />
    </div>
  )
}
