import { expect } from '../fixtures/v2Mock'
import { expectAlignedList, expectNoSidewaysScroll } from '../helpers/lists'
import { expectCleanText } from '../helpers/text'
import { forEachViewport } from '../helpers/viewports'

// Lane C, history half: the list of past conversations and a conversation opened as plain text.
// The delegated-run half (run tree, merge card) is added by task C6.
forEachViewport('chat lists past conversations and opens one', async ({ page }) => {
  await page.goto('/#chat')
  await expect(page.locator('.app-rail-btn[aria-current=page]')).toBeVisible()
  await expect(page.locator('.u-list[data-list="sessions"]')).toBeVisible()
  await expectAlignedList(page, 'sessions')
  await page.locator('.u-list[data-list="sessions"] .u-list-click').first().click()
  await expect(page.locator('.chat-turn').first()).toBeVisible()
  await expectCleanText(page)
  await expectNoSidewaysScroll(page)
})
