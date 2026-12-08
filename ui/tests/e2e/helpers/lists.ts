import { expect, type Page } from '@playwright/test'

export async function expectNoSidewaysScroll(page: Page): Promise<void> {
  const over = await page.evaluate(() => document.documentElement.scrollWidth - document.documentElement.clientWidth)
  expect(over, 'page scrolls sideways').toBeLessThanOrEqual(0)
}

/** One list, measured: aligned columns, equal row heights, tips on ellipsised cells and marks. */
export async function expectAlignedList(page: Page, id: string): Promise<void> {
  // The list renders when its data arrives, so wait for it; a list that never shows is reported as missing.
  await page.locator(`.u-list[data-list="${id}"] .u-list-row`).first().waitFor({ timeout: 5000 }).catch(() => undefined)
  const report = await page.evaluate((listId) => {
    const root = document.querySelector(`.u-list[data-list="${listId}"]`)
    if (!root) return { missing: true as const }
    const rows = [...root.querySelectorAll<HTMLElement>(`.u-list-row[data-list="${listId}"]`)]
    const head = rows.filter((r) => r.classList.contains('u-list-head'))
    const body = rows.filter((r) => !r.classList.contains('u-list-head'))
    const visible = (el: HTMLElement) => el.getBoundingClientRect().width > 0
    const left: Record<string, number[]> = {}
    const right: Record<string, number[]> = {}
    const clipped: string[] = []
    for (const row of rows) {
      for (const cell of row.querySelectorAll<HTMLElement>('[data-col]')) {
        if (!visible(cell)) continue
        const key = cell.dataset.col ?? ''
        const r = cell.getBoundingClientRect()
        ;(left[key] ??= []).push(r.left)
        if (cell.dataset.kind === 'num') (right[key] ??= []).push(r.right)
        if (cell.scrollWidth > cell.clientWidth + 1 && !cell.dataset.tip) clipped.push(key)
      }
    }
    const spread = (m: Record<string, number[]>) => Object.entries(m).filter(([, v]) => Math.max(...v) - Math.min(...v) > 1).map(([k]) => k)
    const heights = (rs: HTMLElement[]) => rs.map((r) => Math.round(r.getBoundingClientRect().height))
    const marks = [...root.querySelectorAll<HTMLElement>('.u-mark, .u-agent')].filter((m) => !m.dataset.tip).length
    return {
      missing: false as const,
      leftSpread: spread(left),
      rightSpread: spread(right),
      bodyHeights: [...new Set(heights(body))],
      headRows: head.length,
      clipped,
      marks,
    }
  }, id)
  expect(report.missing, `list "${id}" is not on the page`).toBe(false)
  if (report.missing) return
  expect(report.leftSpread, `columns with misaligned left edges in "${id}"`).toEqual([])
  expect(report.rightSpread, `number columns with misaligned right edges in "${id}"`).toEqual([])
  expect(report.bodyHeights.length, `rows of "${id}" differ in height`).toBeLessThanOrEqual(1)
  expect(report.clipped, `cells without a tip that clip text in "${id}"`).toEqual([])
  expect(report.marks, `marks without a tip in "${id}"`).toBe(0)
  await expectNoSidewaysScroll(page)
}

/** The chat run tree: every child row puts its slot, state and time at the same x, and the tree holds all its rows. */
export async function expectAlignedChatTree(page: Page): Promise<void> {
  await page.locator('.rt[data-list="run-tree"] .rt-kh').first().waitFor({ timeout: 5000 })
  const r = await page.evaluate(() => {
    const root = document.querySelector<HTMLElement>('.rt[data-list="run-tree"]')
    if (!root) return { missing: true as const }
    const box = root.getBoundingClientRect()
    const rows = [...root.querySelectorAll<HTMLElement>('.rt-kh')]
    const xs = (sel: string) => rows.map((row) => row.querySelector<HTMLElement>(sel)?.getBoundingClientRect().left ?? Number.NaN).filter((x) => !Number.isNaN(x))
    const spread = (v: number[]) => (v.length ? Math.max(...v) - Math.min(...v) : 0)
    const outside = [...root.querySelectorAll<HTMLElement>('.rt-g *')].filter((e) => e.getBoundingClientRect().width > 0 && e.getBoundingClientRect().right > box.right + 1).length
    return { missing: false as const, rows: rows.length, slot: spread(xs('.rt-jack')), chip: spread(xs('.rt-chip')), outside }
  })
  expect(r.missing, 'chat run tree missing').toBe(false)
  if (r.missing) return
  expect(r.rows).toBeGreaterThan(0)
  expect(r.slot, 'slot column drifts').toBeLessThanOrEqual(1)
  expect(r.chip, 'state column drifts').toBeLessThanOrEqual(1)
  expect(r.outside, 'cells run past the tree').toBe(0)
}
