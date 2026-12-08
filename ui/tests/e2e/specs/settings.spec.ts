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

forEachViewport('settings secrets and health lists are aligned', async ({ page }) => {
  await page.goto('/#settings/secrets')
  await expectAlignedList(page, 'secrets')
  await expectCleanText(page)
  await page.goto('/#settings/health')
  await expectAlignedList(page, 'health')
  await expectCleanText(page)
})

forEachViewport('settings backup leaves keys out and restore shows what changes', async ({ page }) => {
  await page.goto('/#settings/backup')
  await expect(page.locator('#se-bkkeys [role=switch]')).toHaveAttribute('aria-checked', 'false')
  await page.locator('#se-restore .u-btn').click()
  await page.locator('.u-modal input[type=file]').setInputFiles({ name: 'b.json', mimeType: 'application/json', buffer: Buffer.from('{"settings":{}}') })
  await expect(page.locator('.u-modal')).toContainText('network.public_url')
  await page.locator('#se-restore-ok .u-btn').click()
  await expect(page.locator('.u-modal')).toHaveCount(0)
  await expectCleanText(page)
  await expectNoSidewaysScroll(page)
})

forEachViewport('settings reset waits for the box name', async ({ page }) => {
  await page.goto('/#settings/backup')
  await page.locator('#se-reset-btn .u-btn').click()
  await expect(page.locator('.u-modal .u-btn-danger')).toBeDisabled()
})

forEachViewport('settings about shows the version', async ({ page }) => {
  await page.goto('/#settings/about')
  await expect(page.locator('#se-version')).toContainText('2.0.2')
  await expectCleanText(page)
  await expectNoSidewaysScroll(page)
})
