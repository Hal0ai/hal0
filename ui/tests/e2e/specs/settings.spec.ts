import { readFile } from 'node:fs/promises'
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

forEachViewport('settings updates pins a version and lists the components', async ({ page }) => {
  await page.goto('/#settings/updates')
  await expect(page.locator('#se-pin')).toBeVisible()
  await expect(page.locator('#se-pin')).toContainText('Type a version to install it.')
  await page.locator('#se-pin input').fill('2.0.1')
  await expect(page.locator('#se-pin')).not.toContainText('Type a version to install it.')
  await page.locator('#se-pin .u-btn').click()
  await expect(page.getByText('Install version 2.0.1?')).toBeVisible()
  await expectCleanText(page)
  await expectNoSidewaysScroll(page)
})

forEachViewport('settings updates names a withdrawn latest release', async ({ page, mock }) => {
  mock.variant = 'withdrawn'
  await page.goto('/#settings/updates')
  await expect(page.locator('#se-withdrawn')).toContainText('Latest release withdrawn')
  await expect(page.locator('#se-withdrawn')).toContainText('Broke the installer')
  await page.locator('#se-pin input').fill('2.0.3')
  await page.locator('#se-pin .u-btn').click()
  await expect(page.getByText('was withdrawn by its maintainers')).toBeVisible()
  await expectCleanText(page)
  await expectNoSidewaysScroll(page)
})

forEachViewport('settings health downloads the diagnostics bundle, without logs unless asked', async ({ page }) => {
  // The smallest valid ZIP: an empty archive.
  const zip = Buffer.from('504b0506' + '00'.repeat(18), 'hex')
  const asked: unknown[] = []
  await page.route('**/api/doctor/bundle', (route) => {
    asked.push(route.request().postDataJSON())
    return route.fulfill({ status: 200, contentType: 'application/zip', headers: { 'Content-Disposition': 'attachment; filename="hal0-diagnostics-test.zip"' }, body: zip })
  })
  await page.goto('/#settings/health')
  const card = page.locator('#se-bundle')
  const logs = card.getByRole('switch', { name: 'Include logs' })
  await expect(logs).toHaveAttribute('aria-checked', 'false')
  for (const on of [false, true]) {
    if (on) await logs.click()
    const [file] = await Promise.all([page.waitForEvent('download'), card.getByRole('button', { name: 'Download' }).click()])
    expect(file.suggestedFilename()).toBe('hal0-diagnostics-test.zip')
    expect(await readFile(await file.path())).toEqual(zip)
  }
  expect(asked).toEqual([{ logs: false }, { logs: true }])
})
