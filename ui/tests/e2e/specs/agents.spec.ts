import { expect } from '../fixtures/v2Mock'
import { expectAlignedList, expectNoSidewaysScroll } from '../helpers/lists'
import { expectCleanText } from '../helpers/text'
import { forEachViewport } from '../helpers/viewports'

forEachViewport('agents opens', async ({ page }) => {
  await page.goto('/#agents')
  await expect(page.locator('.app-rail-btn[aria-current=page]')).toBeVisible()
  await expect(page.locator('.agents-card').first()).toBeVisible()
  await expectCleanText(page)
  await expectNoSidewaysScroll(page)
})

forEachViewport('the grants of an agent keep their lists aligned', async ({ page }) => {
  await page.goto('/#agents')
  await page.locator('.agents-card').first().click()
  await page.getByRole('button', { name: 'Grants' }).click()
  await expectAlignedList(page, 'agent-reach')
  await expectAlignedList(page, 'agent-delegates')
  await expectCleanText(page)
})
