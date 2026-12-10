import type { Page } from '@playwright/test'
import { expect } from '../fixtures/v2Mock'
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

async function expectFits(page: Page, selector: string) {
  const box = await page.locator(selector).first().boundingBox()
  const vp = page.viewportSize()!
  expect(box).not.toBeNull()
  expect(box!.x).toBeGreaterThanOrEqual(0)
  expect(box!.x + box!.width).toBeLessThanOrEqual(vp.width + 1)
  await expectNoSidewaysScroll(page)
  await expectCleanText(page)
}

forEachViewport('new slot: backend list, device pills and the download note', async ({ page }) => {
  await page.goto('/#slots')
  await page.locator('header').getByRole('button', { name: 'New slot' }).click()
  const dialog = page.locator('.u-modal')
  await expect(dialog.getByRole('radiogroup', { name: 'Backend' })).toBeVisible()
  await expect(dialog.locator('[role=radio][aria-checked=true]')).toHaveCount(1)
  await shot(page, 'new-slot')
  await dialog.getByRole('radio').filter({ hasText: 'Kokoro' }).click()
  await expect(dialog).toContainText('downloads this build first')
  await shot(page, 'new-slot-not-installed')
  await expectFits(page, '.u-modal')
})

forEachViewport('slot drawer: footer buttons carry text, quick tuning sets and clears a value', async ({ page }) => {
  await page.goto('/#slots')
  await page.locator('.u-list-row[data-list=slots]').filter({ hasText: 'Qwen3 8B' }).first().click({ position: { x: 5, y: 5 } })
  const drawer = page.getByRole('dialog')
  for (const name of ['Unload', 'Restart', 'Rename', 'Delete']) await expect(drawer.getByRole('button', { name, exact: true })).toContainText(name)
  const ctx = drawer.getByRole('textbox', { name: 'Context size' })
  await expect(ctx).toHaveAttribute('placeholder', '32768')
  await ctx.fill('16384')
  await expect(drawer.getByRole('button', { name: 'Apply and restart' })).toBeEnabled()
  await shot(page, 'slot-drawer-edited')
  await drawer.getByRole('button', { name: /Use the profile/ }).first().click()
  await expect(ctx).toHaveValue('')
  await expect(drawer.getByRole('button', { name: 'Apply and restart' })).toBeDisabled()
  await shot(page, 'slot-drawer')
  await expectFits(page, '[role=dialog]')
})

forEachViewport('model drawer: files and a suggested profile, no Tune', async ({ page }) => {
  await page.goto('/#slots/models')
  await page.locator('.u-list-row[data-list=models]').filter({ hasText: 'Qwen3 8B' }).first().click({ position: { x: 5, y: 5 } })
  const drawer = page.getByRole('dialog')
  await expect(drawer).toContainText('Q4_K_M')
  await expect(drawer).not.toContainText('Tune')
  await drawer.getByLabel('Suggested').selectOption('fast')
  await shot(page, 'model-drawer')
  await drawer.getByRole('button', { name: 'Save', exact: true }).click()
  await expect(drawer.getByRole('button', { name: 'Save', exact: true })).toBeDisabled()
  await expectFits(page, '[role=dialog]')
})

forEachViewport('new profile starts from an existing one', async ({ page }) => {
  await page.goto('/#slots/profiles')
  await page.getByRole('button', { name: 'New profile' }).click()
  const dialog = page.locator('.u-modal')
  await expect(dialog.getByLabel('Start from')).toBeVisible()
  await expect(dialog.getByRole('button', { name: 'Save' })).toBeDisabled()
  await dialog.getByRole('textbox', { name: 'Name' }).fill('mine')
  await shot(page, 'new-profile')
  await expectFits(page, '.u-modal')
  await dialog.getByRole('button', { name: 'Save' }).click()
  await expect(page.locator('.u-list-row[data-list=profiles]').filter({ hasText: 'mine' })).toHaveCount(1)
})

forEachViewport('a model the memory slot holds names that slot, and deleting it needs the id typed', async ({ page }) => {
  await page.goto('/#slots/models')
  const row = page.locator('.u-list-row[data-list=models]').filter({ hasText: 'Qwen3 8B' }).first()
  await expect(row).toContainText('memory')
  const del = row.locator('button[aria-label="Delete"]')
  await expect(del).toBeEnabled()
  await del.click()
  const dialog = page.locator('.u-modal')
  await expect(dialog).toContainText('Slots using it move to empty: agent, memory.')
  const confirm = dialog.getByRole('button', { name: 'Delete', exact: true })
  await expect(confirm).toBeDisabled()
  await dialog.getByRole('textbox').fill('qwen3-8b-q4')
  await expect(confirm).toBeEnabled()
  await shot(page, 'delete-model-bound')
  await expectFits(page, '.u-modal')
  await expectNoSidewaysScroll(page)
})
