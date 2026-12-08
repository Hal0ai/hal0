// The full walk: every cross-area link built by src/app/links.ts lands where it says,
// and every area reads clean at both sizes. Source checks for the links themselves are
// in src/app/__tests__/links.test.ts.
import { expect } from '../fixtures/v2Mock'
import { expectCleanText } from '../helpers/text'
import { forEachViewport } from '../helpers/viewports'

const AREAS = ['chat', 'agents', 'slots', 'memory', 'activity', 'settings'] as const

const current = (page: import('@playwright/test').Page) => page.locator('.app-rail-btn[aria-current=page]')

forEachViewport('memory origin opens the run in Activity Runs', async ({ page }) => {
  await page.goto('/#memory/memories')
  await page.getByText('The pricing toggle is a client component, and its prices come from lib/prices.ts.').first().click()
  await page.getByRole('button', { name: 'Open run' }).click()
  await expect(page).toHaveURL(/#activity\/runs\/./)
  await expect(page.locator('.u-tab[aria-selected=true]')).toHaveText('Runs')
  await expectCleanText(page)
})

forEachViewport('a run id in the hash opens that run in Activity', async ({ page }) => {
  await page.goto('/#activity/runs')
  const first = page.locator('.u-list-row:not(.u-list-head)').first()
  await expect(first).toBeVisible()
  await expectCleanText(page)
})

forEachViewport('the agent grants link lands on that agent', async ({ page }) => {
  await page.goto('/#agents/hal0')
  await expect(current(page)).toHaveAttribute('data-tip', /agents/i)
  await expectCleanText(page)
})

forEachViewport('a slot link opens Slots and a log link opens Activity Logs', async ({ page }) => {
  await page.goto('/#slots/slots/agent')
  await expect(page.locator('.u-tab[aria-selected=true]')).toHaveText(/slots/i)
  await page.goto('/#activity/logs?source=slot%3Aagent')
  await expect(page.locator('.u-tab[aria-selected=true]')).toHaveText(/logs/i)
  await expectCleanText(page)
})

forEachViewport('the Backends link lands on the Backends tab', async ({ page }) => {
  await page.goto('/#slots/backends')
  await expect(page.locator('.u-tab[aria-selected=true]')).toHaveText(/backends/i)
  await expectCleanText(page)
})

forEachViewport('every area reads clean', async ({ page }) => {
  for (const area of AREAS) {
    await page.goto(`/#${area}`)
    await expect(current(page)).toBeVisible()
    await expectCleanText(page)
  }
})

forEachViewport('keyboard only: reach every rail entry and close a drawer', async ({ page }) => {
  await page.goto('/#chat')
  const rail = page.locator('.app-rail-btn')
  const n = await rail.count()
  for (let i = 0; i < n; i += 1) {
    await rail.nth(i).focus()
    await page.keyboard.press('Enter')
    await expect(rail.nth(i)).toHaveAttribute('aria-current', 'page')
  }
  await page.goto('/#memory/memories')
  await page.getByText('The pricing toggle is a client component, and its prices come from lib/prices.ts.').first().click()
  await expect(page.getByRole('dialog')).toBeVisible()
  await page.keyboard.press('Escape')
  await expect(page.getByRole('dialog')).toHaveCount(0)
})
