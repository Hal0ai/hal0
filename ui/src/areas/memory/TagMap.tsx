import { useMemo, useState } from 'react'
import { Card, count } from '../../ui'
import type { BankTag } from '../../api/v2/memory'
import { LABEL_MIN_R, MAP_H, MAP_W, layoutBubbles, shortTagLabel } from './tag-map'
import { COPY, text } from './copy'

/** How many tags the text list shows before "more". */
const LISTED = 24

export interface TagMapProps {
  tags: BankTag[]
  /** Memories in the bank. */
  total: number
  onTag: (tag: string) => void
}

/** The tags of a bank as bubbles, sized by how many memories carry each. Clicking one filters by it. */
export function TagMap({ tags, total, onTag }: TagMapProps) {
  const bubbles = useMemo(() => layoutBubbles(tags), [tags])
  const [list, setList] = useState(false)
  const [all, setAll] = useState(false)
  const shown = all ? tags : tags.slice(0, LISTED)
  return (
    <Card title={COPY.label.tagMap} tip={COPY.tip.tagMap} actions={<span className="mm-count">{text.memoriesFig(total)}</span>}>
      {tags.length === 0 ? (
        <p className="mm-empty">{COPY.text.tagMapEmpty}</p>
      ) : (
        <svg className="mm-tagmap" viewBox={`0 0 ${MAP_W} ${MAP_H}`} role="group" aria-label={text.tagMapLabel(tags.length)}>
          {bubbles.map((b) => (
            <g
              key={b.tag}
              className="mm-bubble"
              data-tone={b.tone}
              role="button"
              tabIndex={0}
              aria-label={`${b.tag}, ${text.memoriesFig(b.count)}`}
              data-tip={`${b.tag} · ${count(b.count)}`}
              onClick={() => onTag(b.tag)}
              onKeyDown={(e) => {
                if (e.key === 'Enter' || e.key === ' ') {
                  e.preventDefault()
                  onTag(b.tag)
                }
              }}
            >
              <circle cx={b.x} cy={b.y} r={b.r} />
              {b.r >= LABEL_MIN_R ? (
                <>
                  <text x={b.x} y={b.y} className="mm-bubble-name" textAnchor="middle">
                    {shortTagLabel(b.tag)}
                  </text>
                  <text x={b.x} y={b.y + 12} className="mm-bubble-n" textAnchor="middle">
                    {count(b.count)}
                  </text>
                </>
              ) : null}
            </g>
          ))}
        </svg>
      )}
      {tags.length > 0 ? (
        <div className="mm-taglist">
          <button type="button" className="mm-kind-btn" aria-expanded={list} onClick={() => setList((o) => !o)}>
            {list ? COPY.action.hideTagList : COPY.action.showTagList}
          </button>
          {list ? (
            <>
              <ul className="mm-taglist-items">
                {shown.map((t) => (
                  <li key={t.tag}>{`${t.tag}, ${text.memoriesFig(t.count)}`}</li>
                ))}
              </ul>
              {tags.length > LISTED ? (
                <button type="button" className="mm-kind-btn" onClick={() => setAll((x) => !x)}>
                  {all ? COPY.action.showFewer : text.moreTags(tags.length - LISTED)}
                </button>
              ) : null}
            </>
          ) : null}
        </div>
      ) : null}
    </Card>
  )
}
