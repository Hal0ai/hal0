import { expect, test } from '../fixtures/v2Mock'
import { expectAlignedList } from '../helpers/lists'
import { expectCleanText } from '../helpers/text'
import { forEachViewport } from '../helpers/viewports'

/** Set PROOF_DIR to also write a screenshot of each tab there. */
const shot = async (page: import('@playwright/test').Page, name: string) => {
  if (process.env.PROOF_DIR) await page.screenshot({ path: `${process.env.PROOF_DIR}/${name}-${page.viewportSize()?.width}.png`, fullPage: true })
}

forEachViewport('the generate tab shows the form', async ({ page }) => {
  await page.goto('/#image')
  await expect(page.getByRole('button', { name: 'Generate' })).toBeVisible()
  await expectCleanText(page)
  await shot(page, 'generate')
})

forEachViewport('the models tab lists the catalog and the files', async ({ page }) => {
  await page.goto('/#image/models')
  await expect(page.locator('.u-list[data-list=image-models]')).toBeVisible()
  await expect(page.locator('.u-list[data-list=image-files]')).toBeVisible()
  await expectAlignedList(page, 'image-models')
  await expectAlignedList(page, 'image-files')
  await expectCleanText(page)
  await shot(page, 'models')
})

forEachViewport('the monitor tab shows the engine', async ({ page }) => {
  await page.goto('/#image/monitor')
  await expect(page.getByRole('tab', { name: 'Monitor' })).toBeVisible()
  await expectCleanText(page)
  await shot(page, 'monitor')
})

forEachViewport('the gallery shows thumbnails and a detail drawer', async ({ page }) => {
  await page.goto('/#image/gallery')
  await expect(page.locator('.im-thumb').first()).toBeVisible()
  await expectCleanText(page)
  await shot(page, 'gallery')
  await page.locator('.im-thumb').first().click()
  await expect(page.getByRole('button', { name: 'Copy prompt' })).toBeVisible()
  await expectCleanText(page)
  await shot(page, 'gallery-detail')
})
