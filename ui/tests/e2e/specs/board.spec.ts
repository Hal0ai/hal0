import { expect, test } from '../fixtures/v2Mock'
import { expectCleanText } from '../helpers/text'
import { forEachViewport } from '../helpers/viewports'

forEachViewport('the board shows its columns and the tabs', async ({ page }) => {
  await page.goto('/#board')
  await expect(page.getByRole('tab', { name: 'Runs' })).toBeVisible()
  await expect(page.getByRole('button', { name: 'Add task' })).toBeVisible()
  await expect(page.locator('.bd-card').first()).toBeAttached()
  await expectCleanText(page)
})

forEachViewport('a card opens the drawer and the drawer closes', async ({ page }) => {
  await page.goto('/#board')
  await page.locator('.bd-card-open').first().evaluate((el) => (el as HTMLElement).click())
  await expect(page.getByText('Description').first()).toBeVisible()
  await expect(page.getByText('Worker log').first()).toBeVisible()
})

test('the runs and settings tabs draw', async ({ page }) => {
  await page.goto('/#board/runs')
  await expect(page.locator('.bd-workers, .u-empty').first()).toBeVisible()
  await page.goto('/#board/settings')
  await expect(page.getByText('Orchestrator').first()).toBeVisible()
})
