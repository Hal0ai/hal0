import { expect, failRoute, test } from '../fixtures/v2Mock'
import { expectNoSidewaysScroll } from '../helpers/lists'
import { expectCleanText } from '../helpers/text'
import { forEachViewport } from '../helpers/viewports'

const AREAS = ['chat', 'agents', 'slots', 'image', 'memory', 'board', 'activity', 'settings'] as const

forEachViewport('opens on chat', async ({ page }) => {
  await page.goto('/')
  await expect(page.locator('.app-rail-btn[aria-current=page]')).toHaveText('Chat')
})

forEachViewport('each of the eight areas opens with clean text', async ({ page }) => {
  for (const a of AREAS) {
    await page.goto(`/#${a}`)
    await expect(page.locator('.app-rail-btn[aria-current=page]')).toBeVisible()
    await expectCleanText(page)
  }
})

forEachViewport('no sideways scroll in any area', async ({ page }) => {
  for (const a of AREAS) {
    await page.goto(`/#${a}`)
    await expect(page.locator('.app-main')).toBeVisible()
    await expectNoSidewaysScroll(page)
  }
})

forEachViewport('a failed area route shows Unavailable and the rail still works', async ({ page }) => {
  await failRoute(page, 'GET', /\/api\/identity\/agents$/, 500)
  await page.goto('/#agents')
  await expect(page.locator('.u-banner-warn')).toBeVisible()
  await page.locator('.app-rail-btn').nth(4).click()
  await expect(page.locator('.app-rail-btn[aria-current=page]')).toHaveText('Memory')
})

test.describe('rail', () => {
  test('has eight buttons', async ({ page }) => {
    await page.goto('/')
    await expect(page.locator('.app-rail-btn')).toHaveCount(8)
  })
})
