import type { Page } from '@playwright/test'
import { expect, failRoute } from '../fixtures/v2Mock'
import { expectNoSidewaysScroll } from '../helpers/lists'
import { expectCleanText } from '../helpers/text'
import { forEachViewport } from '../helpers/viewports'

/** Proof screenshots are written only when PROOF_SHOTS names a directory; a plain run writes none. */
const shot = async (page: Page, name: string) => {
  const dir = process.env.PROOF_SHOTS
  if (!dir) return
  const w = page.viewportSize()!.width > 600 ? '1280' : '390'
  await page.screenshot({ path: `${dir}/${name}-${w}.png` })
}

/** The dialog is inside the screen, its footer is visible, and nothing scrolls sideways. */
async function expectFits(page: Page) {
  const box = await page.locator('[role=dialog]').boundingBox()
  const vp = page.viewportSize()!
  expect(box).not.toBeNull()
  expect(box!.x).toBeGreaterThanOrEqual(0)
  expect(box!.x + box!.width).toBeLessThanOrEqual(vp.width)
  expect(box!.y + box!.height).toBeLessThanOrEqual(vp.height)
  await expectNoSidewaysScroll(page)
  await expectCleanText(page)
}

forEachViewport('add secret dialog: empty, invalid and failed states', async ({ page }) => {
  await page.goto('/#settings/secrets')
  await page.locator('.se-title').waitFor()
  await page.getByRole('button', { name: 'Add' }).first().click()
  const dlg = page.locator('[role=dialog]')
  await expect(dlg.locator('.u-ov-purpose')).toBeVisible()
  // empty: the primary is disabled and the line beneath says why
  await expect(dlg.locator('.u-ov-foot .u-btn-primary')).toBeDisabled()
  await expect(dlg.locator('.u-ov-why')).not.toHaveText('')
  await expectFits(page)
  await shot(page, 'add-secret-empty')
  // invalid: a value that does not start the way the picked kind does
  await dlg.locator('select').selectOption('GROQ_API_KEY')
  await dlg.locator('input[type=password]').fill('nope')
  await expect(dlg.locator('.u-field-error')).toContainText('gsk_')
  await shot(page, 'add-secret-invalid')
  // failed: the server refuses; the reason shows in the notice zone and the dialog stays open
  await failRoute(page, 'PUT', /\/api\/secrets\/GROQ_API_KEY$/, 500)
  await dlg.locator('input[type=password]').fill(`gsk_${'a'.repeat(52)}`)
  await expect(dlg.locator('.u-ov-foot .u-btn-primary')).toBeEnabled()
  await dlg.locator('.u-ov-foot .u-btn-primary').click()
  await expect(dlg.locator('.u-ov-notice')).toBeVisible()
  await expectFits(page)
  await shot(page, 'add-secret-failed')
})

forEachViewport('import profile dialog: empty and invalid file', async ({ page }) => {
  await page.goto('/#slots/profiles')
  await page.getByRole('button', { name: 'Import profile' }).click()
  const dlg = page.locator('[role=dialog]')
  await expect(dlg.locator('.u-drop')).toBeVisible()
  await expect(dlg.locator('.u-ov-foot .u-btn-primary')).toBeDisabled()
  await expect(dlg.locator('.u-ov-why')).not.toHaveText('')
  await expectFits(page)
  await shot(page, 'import-profile-empty')
  await dlg.locator('input[type=file]').setInputFiles({ name: 'bad.json', mimeType: 'application/json', buffer: Buffer.from('not json') })
  await expect(dlg.locator('.u-ov-notice')).toBeVisible()
  await expect(dlg.locator('.u-drop-text')).toHaveText('bad.json')
  await expectFits(page)
  await shot(page, 'import-profile-failed')
})

forEachViewport('new task dialog: empty and disabled with a reason', async ({ page }) => {
  await page.goto('/#board')
  await page.getByRole('button', { name: 'Add task' }).first().click()
  const dlg = page.locator('[role=dialog]')
  await expect(dlg.locator('.u-ov-purpose')).toBeVisible()
  await expect(dlg.locator('.u-ov-foot .u-btn-primary')).toBeDisabled()
  await expectFits(page)
  await shot(page, 'new-task-empty')
})

forEachViewport('delete model confirm lists what it affects', async ({ page }) => {
  await page.goto('/#slots/models')
  await page.locator('.u-list[data-list=models]').waitFor()
  await page.locator('.u-list[data-list=models] button[aria-label="Delete"]:not([disabled]):not([aria-disabled=true])').first().click()
  const dlg = page.locator('[role=dialog]')
  await expect(dlg.locator('.u-ov-affects')).toBeVisible()
  await expectFits(page)
  await shot(page, 'delete-model')
})

forEachViewport('escape closes only the topmost layer', async ({ page }) => {
  await page.goto('/#board')
  await page.locator('.bd-card-open:visible').first().click()
  const drawer = page.locator('.u-drawer')
  await expect(drawer).toBeVisible()
  await drawer.getByRole('button', { name: 'Delete' }).click()
  await expect(page.locator('.u-modal')).toBeVisible()
  await page.keyboard.press('Escape')
  await expect(page.locator('.u-modal')).toHaveCount(0)
  await expect(drawer).toBeVisible()
  await page.keyboard.press('Escape')
  await expect(drawer).toHaveCount(0)
})
