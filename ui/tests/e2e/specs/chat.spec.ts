import type { Page } from '@playwright/test'
import { emitRunEvents, expect } from '../fixtures/v2Mock'
import { emitSseTyped, waitForSse } from '../fixtures/sseHarness'
import { expectAlignedList, expectNoSidewaysScroll } from '../helpers/lists'
import { expectCleanText } from '../helpers/text'
import { forEachViewport } from '../helpers/viewports'

const ROW = '.chat-sess'

/** On a phone the conversation list sits behind the menu button. */
async function openList(page: Page) {
  const menu = page.locator('.chat-menu button')
  if ((await menu.isVisible()) && !(await page.locator('.chat-side[data-open="true"]').count())) await menu.click()
}

forEachViewport('chat lists past conversations and opens one', async ({ page }) => {
  await page.goto('/#chat')
  await expect(page.locator('.app-rail-btn[aria-current=page]')).toBeVisible()
  await openList(page)
  await expect(page.locator('.chat-sgroup[data-list="sessions"]').first()).toBeVisible()
  await openList(page)
  await page.locator(ROW).first().click()
  await expect(page.locator('.chat-turn').first()).toBeVisible()
  await expectCleanText(page)
  await expectNoSidewaysScroll(page)
})

forEachViewport('a reopened delegated turn shows the run tree and the merge card', async ({ page }) => {
  await page.goto('/#chat')
  await openList(page)
  await page.locator(ROW).first().click()
  await expect(page.locator('.u-list[data-list="run-tree"]')).toBeVisible()
  await expect(page.locator('.u-list[data-list="merge-files"]')).toBeVisible()
  await expectAlignedList(page, 'run-tree')
  await expectAlignedList(page, 'merge-files')
  await expectCleanText(page)
  await expectNoSidewaysScroll(page)
})

forEachViewport('long values keep the tree and the merge files aligned', async ({ page, mock }) => {
  mock.variant = 'long'
  await page.goto('/#chat')
  await openList(page)
  await page.locator(ROW).first().click()
  await expectAlignedList(page, 'run-tree')
  await expectAlignedList(page, 'merge-files')
  await expectNoSidewaysScroll(page)
})

forEachViewport('a stream the page cannot read turns the turn plain and keeps its text', async ({ page }) => {
  await page.goto('/#chat')
  await page.locator('textarea').fill('Tidy the landing page')
  await page.keyboard.press('Enter')
  await waitForSse(page, '/events')
  const runId = await page.evaluate(() => Object.keys((window as unknown as { __sseStreams: Record<string, unknown> }).__sseStreams).map((u) => u.match(/\/api\/runs\/([^/]+)\/events/)?.[1]).find(Boolean) as string)
  await emitRunEvents(page, runId, [{ seq: 1, type: 'text.delta', run_id: runId, text: 'I started on the header ' }])
  await expect(page.locator('.chat-text').last()).toContainText('I started on the header')
  for (let i = 0; i < 3; i++) await emitSseTyped(page, '/events', 'text.delta', 'not json')
  await expect(page.locator('.chat-turn-agent').last()).toContainText('Plain text')
  await expect(page.locator('.chat-plain').last()).toContainText('I started on the header')
  await expectCleanText(page)
})
