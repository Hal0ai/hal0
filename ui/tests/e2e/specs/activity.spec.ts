import { expect } from '../fixtures/v2Mock'
import { expectNoSidewaysScroll } from '../helpers/lists'
import { expectCleanText } from '../helpers/text'
import { forEachViewport } from '../helpers/viewports'

// Placeholder from lane F. The activity lane replaces this with its own flows and expectAlignedList calls.
forEachViewport('activity opens', async ({ page }) => {
  await page.goto('/#activity')
  await expect(page.locator('.app-rail-btn[aria-current=page]')).toBeVisible()
  await expectCleanText(page)
  await expectNoSidewaysScroll(page)
})
