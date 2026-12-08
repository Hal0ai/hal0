import { expect } from '../fixtures/v2Mock'
import { expectNoSidewaysScroll } from '../helpers/lists'
import { expectCleanText } from '../helpers/text'
import { forEachViewport } from '../helpers/viewports'

// Placeholder from lane F. The settings lane replaces this with its own flows and expectAlignedList calls.
forEachViewport('settings opens', async ({ page }) => {
  await page.goto('/#settings')
  await expect(page.locator('.app-rail-btn[aria-current=page]')).toBeVisible()
  await expectCleanText(page)
  await expectNoSidewaysScroll(page)
})
