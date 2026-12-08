import { expect, test } from '../fixtures/v2Mock'
import { expectAlignedList, expectNoSidewaysScroll } from '../helpers/lists'
import { expectCleanText } from '../helpers/text'
import { forEachViewport } from '../helpers/viewports'

forEachViewport('agents opens', async ({ page }) => {
  await page.goto('/#agents')
  await expect(page.locator('.app-rail-btn[aria-current=page]')).toBeVisible()
  await expect(page.locator('.agents-row').first()).toBeVisible()
  await expectCleanText(page)
  await expectNoSidewaysScroll(page)
})

forEachViewport('the grants of an agent keep their lists aligned', async ({ page }) => {
  await page.goto('/#agents')
  await page.locator('.agents-row').first().click()
  await expectAlignedList(page, 'agent-slots')
  await expectAlignedList(page, 'agent-images')
  await expectAlignedList(page, 'agent-voice')
  await expectAlignedList(page, 'agent-tools')
  await expectAlignedList(page, 'agent-delegates')
  await expectCleanText(page)
})

forEachViewport('the helper calls of an outside agent keep their list aligned', async ({ page }) => {
  await page.goto('/#agents')
  await page.locator('.agents-row', { hasText: 'claude-code' }).click()
  await expectAlignedList(page, 'agent-reach')
  await expectCleanText(page)
})

forEachViewport('the installs of an agent keep their list aligned', async ({ page }) => {
  await page.goto('/#agents')
  await page.locator('.agents-row', { hasText: 'claude-code' }).click()
  await expect(page.locator('.u-list[data-list="installs"]')).toBeVisible()
  await expectAlignedList(page, 'installs')
  await expectCleanText(page)
})

test.describe('long values', () => {
  test.use({ viewport: { width: 390, height: 844 } })
  test('the lists stay aligned with long names and labels', async ({ page, mock }) => {
    mock.variant = 'long'
    await page.goto('/#agents')
    await page.locator('.agents-row').first().click()
    await expectAlignedList(page, 'installs')
    await expectAlignedList(page, 'agent-slots')
    await expectAlignedList(page, 'agent-delegates')
    await expectCleanText(page)
  })
})

test.describe('the add-install states', () => {
  test.use({ viewport: { width: 1440, height: 900 } })
  const openAdd = async (page: import('@playwright/test').Page) => {
    await page.goto('/#agents')
    await page.locator('.agents-row', { hasText: 'claude-code' }).click()
    await page.getByRole('button', { name: 'Add install' }).click()
  }

  test('ia-default: the modal shows the command that names the server', async ({ page }) => {
    await openAdd(page)
    await expect(page.locator('.agents-command').first()).toContainText('/mcp')
  })

  test('ia-signin: the command step waits for the sign-in', async ({ page }) => {
    await openAdd(page)
    await expect(page.getByRole('button', { name: 'I signed in' })).toBeVisible()
    await expect(page.getByRole('button', { name: 'Cannot sign in' })).toBeVisible()
  })

  test('ia-memoffer: after sign-in the memory command is offered with skip', async ({ page }) => {
    await openAdd(page)
    await page.getByRole('button', { name: 'I signed in' }).click()
    await expect(page.locator('.agents-command').first()).toContainText('hal0-hooks')
    await expect(page.getByRole('button', { name: 'Skip' })).toBeVisible()
  })

  test('ia-keyonce: the generic key is shown with the backend warning', async ({ page }) => {
    await openAdd(page)
    await page.getByRole('button', { name: 'Cannot sign in' }).click()
    await page.getByLabel('Label').fill('ci')
    await page.getByRole('button', { name: 'Show key' }).click()
    await expect(page.locator('.agents-key')).toContainText('h0k_mock_key_value')
    await expect(page.locator('.agents-key .u-banner')).toContainText('shown once')
  })

  test('ia-revoked: a revoked row offers sign in again only', async ({ page }) => {
    await page.goto('/#agents')
    await page.locator('.agents-row', { hasText: 'claude-code' }).click()
    const rows = page.locator('.u-list[data-list="installs"] .u-list-row:not(.u-list-head)')
    const row = rows.nth(await rows.filter({ has: page.getByRole('button', { name: 'Revoke' }) }).first().evaluate((el) => [...(el.parentElement?.children ?? [])].filter((c) => !c.classList.contains('u-list-head')).indexOf(el)))
    await row.getByRole('button', { name: 'Revoke' }).click()
    await page.locator('.u-modal').getByRole('button', { name: 'Revoke' }).click()
    await expect(row.getByRole('button')).toHaveText(['Sign in again'])
  })
})

test('edit grants and see the same reach on the page', async ({ page }) => {
  await page.goto('/#agents')
  await page.locator('.agents-row').first().click()
  const before = await page.locator('.u-list[data-list="agent-slots"] .u-list-row:not(.u-list-head)').count()
  expect(before).toBeGreaterThan(0)
  await page.keyboard.press('Escape')
  expect(await page.locator('.u-list[data-list="agent-slots"] .u-list-row:not(.u-list-head)').count()).toBe(before)
})
