// #3988: the weekly benchmark no longer runs on a fresh install; the Run tab offers it
// and says what an exclusive run costs before it starts. Server-side render, no DOM.
import { renderToStaticMarkup } from 'react-dom/server'
import { describe, expect, it } from 'vitest'

import { ExclusiveRunNotice } from '../Benchmarks'

describe('ExclusiveRunNotice', () => {
  it('states the downtime of an exclusive run before it starts', () => {
    const html = renderToStaticMarkup(<ExclusiveRunNotice exclusive />)
    expect(html).toContain('stops the loaded GPU slots')
    expect(html).toContain('up to 4 hours')
    expect(html).toContain('smoke suite')
    expect(html).toContain('systemctl enable --now hal0-bench.timer')
  })

  it('says a shared run leaves the slots answering', () => {
    const html = renderToStaticMarkup(<ExclusiveRunNotice exclusive={false} />)
    expect(html).toContain('keep answering')
    expect(html).not.toContain('stops the loaded GPU slots')
  })
})
