// @vitest-environment happy-dom
// The shared waits' bounds (#4114, #4194): a wait that never ends fails, naming what it waited for.
import { describe, expect, it } from 'vitest'
import { waitForDom } from './settle-queries'

;(globalThis as unknown as { IS_REACT_ACT_ENVIRONMENT: boolean }).IS_REACT_ACT_ENVIRONMENT = true

describe('waitForDom', () => {
  it('returns as soon as the check holds', async () => {
    let n = 0
    await waitForDom(() => ++n >= 3, 'the third look')
    expect(n).toBe(3)
  })

  it('fails at the bound, naming what never appeared', async () => {
    await expect(waitForDom(() => false, 'the form holding Coder')).rejects.toThrow(
      /still waiting after 250 ticks for the form holding Coder/,
    )
  })
})
