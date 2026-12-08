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
  // On a phone each key folds into a card whose height follows its chips, so only the wide table must line up.
  if (page.viewportSize()!.width > 600) await expectAlignedList(page, 'keys')
  await expectCleanText(page)
  await expectNoSidewaysScroll(page)
})

forEachViewport('settings storage and hardware pages are clean', async ({ page }) => {
  await page.goto('/#settings/storage')
  await expectCleanText(page)
  await expectNoSidewaysScroll(page)
  await page.goto('/#settings/hardware')
  await expectCleanText(page)
  await expectNoSidewaysScroll(page)
})

forEachViewport('settings secrets list is aligned and health is clean', async ({ page }) => {
  await page.goto('/#settings/secrets')
  await expectAlignedList(page, 'secrets')
  await expectCleanText(page)
  await page.goto('/#settings/health')
  await expectCleanText(page)
  await expectNoSidewaysScroll(page)
})

forEachViewport('settings backup and reset offer no control the box cannot honour', async ({ page }) => {
  await page.goto('/#settings/backup')
  for (const id of ['#se-backup', '#se-restore', '#se-reset']) await expect(page.locator(id)).toContainText('not available yet')
  await expect(page.locator('.se-row button, .se-row input, .se-row [role=switch]')).toHaveCount(0)
  await expectCleanText(page)
  await expectNoSidewaysScroll(page)
})

forEachViewport('settings about shows the version', async ({ page }) => {
  await page.goto('/#settings/about')
  await expect(page.locator('#se-version')).toContainText('2.0.2')
  await expectCleanText(page)
  await expectNoSidewaysScroll(page)
})
