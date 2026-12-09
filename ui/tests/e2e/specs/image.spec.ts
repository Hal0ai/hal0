import { expect, test } from '../fixtures/v2Mock'
import { expectAlignedList } from '../helpers/lists'
import { expectCleanText } from '../helpers/text'
import { forEachViewport } from '../helpers/viewports'

forEachViewport('the models tab lists the catalog and the files', async ({ page }) => {
  await page.goto('/#image/models')
  await expect(page.locator('.u-list[data-list=image-models]')).toBeVisible()
  await expect(page.locator('.u-list[data-list=image-files]')).toBeVisible()
  await expectAlignedList(page, 'image-models')
  await expectAlignedList(page, 'image-files')
  await expectCleanText(page)
})

forEachViewport('the monitor tab shows the engine', async ({ page }) => {
  await page.goto('/#image/monitor')
  await expect(page.getByRole('tab', { name: 'Monitor' })).toBeVisible()
  await expectCleanText(page)
})
