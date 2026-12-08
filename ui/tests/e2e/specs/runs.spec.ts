import type { Page } from '@playwright/test'
import { expect } from '../fixtures/v2Mock'
import { expectAlignedList, expectNoSidewaysScroll } from '../helpers/lists'
import { expectCleanText } from '../helpers/text'
import { forEachViewport } from '../helpers/viewports'

/**
 * The runs kit has no area of its own: the chat lane mounts it in the thread and the
 * activity lane in its Runs tab. This spec mounts it in the page, so the two lists of the
 * kit are measured at both widths while those lanes build.
 */
async function mountRuns(page: Page, variant: 'default' | 'long'): Promise<void> {
  await page.evaluate(async (v) => {
    const harness = await import('/tests/e2e/fixtures/runsHarness.ts')
    const host = document.createElement('div')
    host.id = 'runs-harness'
    // First in the body: the kit is measured here, not in whatever area mounts it later.
    document.body.insertBefore(host, document.body.firstChild)
    harness.mountRuns(host, v)
  }, variant)
}

forEachViewport('the run tree and the merge card', async ({ page }) => {
  await page.goto('/#chat')
  await mountRuns(page, 'default')
  await expect(page.locator('.u-list[data-list=run-tree]')).toBeVisible()
  await expectAlignedList(page, 'run-tree')
  await expectAlignedList(page, 'merge-files')
  await expectCleanText(page)
  await expectNoSidewaysScroll(page)
})

forEachViewport('the run tree with long values', async ({ page }) => {
  await page.goto('/#chat')
  await mountRuns(page, 'long')
  await expect(page.locator('.u-list[data-list=run-tree]')).toBeVisible()
  await expectAlignedList(page, 'run-tree')
  await expectAlignedList(page, 'merge-files')
  await expectCleanText(page)
  await expectNoSidewaysScroll(page)
})
