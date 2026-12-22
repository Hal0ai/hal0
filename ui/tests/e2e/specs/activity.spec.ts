import { expect } from '../fixtures/v2Mock'
import { expectAlignedList } from '../helpers/lists'
import { expectCleanText } from '../helpers/text'
import { forEachViewport } from '../helpers/viewports'

const TAB = (name: string) => `.u-tab:has-text("${name}")`

forEachViewport('activity opens on Now with five tabs', async ({ page }) => {
  await page.goto('/#activity')
  await expect(page.locator('.u-tab')).toHaveCount(5)
  // The tab also carries the number of open items once they load.
  await expect(page.locator('.u-tab').nth(0)).toHaveText(/^Now\d*$/)
  await expect(page.locator('.u-tab').nth(1)).toHaveText('Runs')
  await expect(page.locator('.u-tab').nth(4)).toHaveText('Logs')
  await expect(page.locator('.app-rail-btn[aria-current=page]')).toBeVisible()
  await expectCleanText(page)
})

forEachViewport('diagnostics lists the plugin health', async ({ page }) => {
  await page.goto('/#activity')
  await page.getByRole('button', { name: 'Diagnostics bundle' }).click()
  await expect(page.locator('.u-list[data-list="plugin"] .u-list-row')).toHaveCount(5)
  await expectAlignedList(page, 'plugin')
})

forEachViewport('the now tab lists hardware and serving', async ({ page }) => {
  await page.goto('/#activity')
  await expect(page.locator('.u-list[data-list="hardware"] .u-list-row')).toHaveCount(7)
  await expect(page.locator('.u-list[data-list="serving"] .u-list-row')).toHaveCount(3)
  await expect(page.locator('.u-list[data-list="plugin"]')).toHaveCount(0)
  await expectAlignedList(page, 'hardware')
  await expectAlignedList(page, 'serving')
  await expectCleanText(page)
})

forEachViewport('the usage tab lists by slot and by model', async ({ page }) => {
  await page.goto('/#activity/usage')
  await expect(page.locator('.u-list[data-list="usage"] .u-list-row')).toHaveCount(3)
  await expectAlignedList(page, 'usage')
  await page.locator('.u-seg-opt', { hasText: 'By model' }).click()
  await expect(page.locator('.u-list[data-list="usage"] .u-list-row')).toHaveCount(3)
  await expectAlignedList(page, 'usage')
  await expectCleanText(page)
})

forEachViewport('the events tab filters and opens a row', async ({ page }) => {
  await page.goto('/#activity/events')
  await expect(page.locator('.u-list[data-list="events"] .u-list-row')).toHaveCount(9)
  await expectAlignedList(page, 'events')
  await page.locator('select.u-input').first().selectOption('slot')
  await expect(page.locator('.u-list[data-list="events"] .u-list-row')).toHaveCount(3)
  await expectAlignedList(page, 'events')
  await expectCleanText(page)
})

forEachViewport('the logs tab shows the journal', async ({ page }) => {
  await page.goto('/#activity/logs')
  await expect(page.locator('.ac-log-line')).toHaveCount(6)
  await expectCleanText(page)
})

forEachViewport('the runs tab lists roots and opens a run with its tree and merge', async ({ page }) => {
  await page.goto('/#activity/runs')
  await expect(page.locator('.u-list[data-list="actruns"] .u-list-row:not(.u-list-head)').first()).toBeVisible()
  await expectAlignedList(page, 'actruns')
  await page.locator('.u-list[data-list="actruns"] .u-list-row:not(.u-list-head)').first().click()
  await expect(page.locator('.u-list[data-list="run-tree"]')).toBeVisible()
  await expect(page.locator('.runs-merge-compact')).toBeVisible()
  await expectAlignedList(page, 'run-tree')
  await expectCleanText(page)
})

forEachViewport('a run id in the route opens that run', async ({ page }) => {
  await page.goto('/#activity/runs/run-4f2a')
  await expect(page.locator('.u-list[data-list="run-tree"]')).toBeVisible()
  await expectAlignedList(page, 'run-tree')
  await expectCleanText(page)
})

forEachViewport('the runs tab holds long values', async ({ page, mock }) => {
  mock.variant = 'long'
  await page.goto('/#activity/runs/run-4f2a')
  await expect(page.locator('.u-list[data-list="actruns"]')).toBeVisible()
  await expectAlignedList(page, 'actruns')
  await expectAlignedList(page, 'run-tree')
  await expectCleanText(page)
})
