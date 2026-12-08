import { expect } from '../fixtures/v2Mock'
import { expectAlignedList, expectNoSidewaysScroll } from '../helpers/lists'
import { expectCleanText } from '../helpers/text'
import { forEachViewport } from '../helpers/viewports'

// The memory area. Each list is checked at both widths, in the default and the long variant.

forEachViewport('memory opens', async ({ page }) => {
  await page.goto('/#memory')
  await expect(page.locator('.app-rail-btn[aria-current=page]')).toBeVisible()
  await expectCleanText(page)
  await expectNoSidewaysScroll(page)
})

forEachViewport('the banks table is aligned', async ({ page }) => {
  await page.goto('/#memory')
  await expectAlignedList(page, 'banks')
  await expectCleanText(page)
})

forEachViewport('the memories list is aligned', async ({ page }) => {
  await page.goto('/#memory/memories')
  await expectAlignedList(page, 'memories')
  await expectCleanText(page)
})
