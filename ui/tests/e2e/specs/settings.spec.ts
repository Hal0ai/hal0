import { expect } from '../fixtures/v2Mock'
import { expectAlignedList, expectNoSidewaysScroll } from '../helpers/lists'
import { expectCleanText } from '../helpers/text'
import { forEachViewport } from '../helpers/viewports'

const SECTIONS = ['access', 'network', 'updates', 'storage', 'hardware', 'secrets', 'health', 'backup', 'about']

forEachViewport('settings opens every section', async ({ page }) => {
  await page.goto('/#settings')
  await expect(page.locator('.app-rail-btn[aria-current=page]')).toBeVisible()
  for (const section of SECTIONS) {
    await page.goto(`/#settings/${section}`)
    await expect(page.locator('.se-title')).toBeVisible()
  }
  await expectCleanText(page)
  await expectNoSidewaysScroll(page)
})

forEachViewport('settings key table is aligned', async ({ page }) => {
  await page.goto('/#settings/access')
  await expectAlignedList(page, 'keys')
  await expectCleanText(page)
})

forEachViewport('settings storage and hardware lists are aligned', async ({ page }) => {
  await page.goto('/#settings/storage')
  await expectAlignedList(page, 'storage')
  await expectCleanText(page)
  await page.goto('/#settings/hardware')
  await expectAlignedList(page, 'devices')
  await expectCleanText(page)
})
