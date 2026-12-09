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

const open = async (page: Page) => {
  await page.goto('/#slots/models')
  await page.getByRole('button', { name: 'Add a model' }).click()
  return page.locator('.u-modal')
}

const fits = async (page: Page) => {
  const box = await page.locator('.u-modal').boundingBox()
  expect(box).not.toBeNull()
  expect(box!.x + box!.width).toBeLessThanOrEqual(page.viewportSize()!.width + 1)
  await expectNoSidewaysScroll(page)
  await expectCleanText(page)
}

forEachViewport('add a model: a folder scan lists what it found and what it could not identify', async ({ page }) => {
  const dialog = await open(page)
  await expect(dialog.getByRole('button', { name: 'Scan' })).toBeDisabled()
  await expect(dialog.locator('.slots-why')).toContainText('folder path')
  await dialog.getByRole('textbox', { name: 'Folder path' }).fill('/models/mine')
  await dialog.getByRole('button', { name: 'Scan' }).click()
  await expect(dialog.getByTestId('scan-row')).toHaveCount(3)
  await expect(dialog.getByTestId('scan-unknown')).toContainText('notes.bin')
  await expect(dialog.getByTestId('scan-unknown')).toContainText('An image asset')
  await shot(page, 'add-folder-scan')
  await fits(page)
})

forEachViewport('add a model: a folder with nothing in it and one outside the model folders', async ({ page }) => {
  const dialog = await open(page)
  await dialog.getByRole('textbox', { name: 'Folder path' }).fill('/models/empty')
  await dialog.getByRole('button', { name: 'Scan' }).click()
  await expect(dialog).toContainText('No models were found')
  await dialog.getByRole('textbox', { name: 'Folder path' }).fill('/etc')
  await dialog.getByRole('button', { name: 'Scan' }).click()
  await expect(dialog).toContainText('outside the model folders')
  await fits(page)
})

forEachViewport('add a model: a partly failed add keeps the refused file selected', async ({ page }) => {
  const dialog = await open(page)
  await dialog.getByRole('textbox', { name: 'Folder path' }).fill('/models/mine')
  await dialog.getByRole('button', { name: 'Scan' }).click()
  await dialog.getByRole('button', { name: 'Add selected' }).click()
  await expect(dialog).toContainText('Some models were not added')
  await expect(dialog.getByTestId('scan-row')).toHaveCount(1)
  await expect(dialog.getByTestId('scan-row').locator('input')).toBeChecked()
  await shot(page, 'add-folder-partial')
  await fits(page)
})

forEachViewport('add a model: Hugging Face shows the suggestion, pulls with progress and ends on the box', async ({ page }) => {
  const dialog = await open(page)
  await dialog.getByRole('button', { name: 'Hugging Face' }).click()
  await dialog.getByRole('textbox', { name: 'Repository' }).fill('Qwen/Qwen3-VL-8B-GGUF')
  await dialog.getByRole('button', { name: 'Look up' }).click()
  await expect(dialog.getByTestId('quant-row')).toHaveCount(3)
  await expect(dialog.getByTestId('suggest-reason')).toContainText('fits now')
  await expect(dialog.getByTestId('quant-row').filter({ hasText: 'Suggested' })).toHaveCount(1)
  // The projector defaults to F16.
  await expect(dialog.getByLabel('Vision projector')).toHaveValue('mmproj-F16.gguf')
  await shot(page, 'add-hf-choose')
  await fits(page)
  await dialog.getByRole('button', { name: 'Pull' }).click()
  await expect(dialog.getByTestId('pull-progress')).toBeVisible()
  await expect(dialog).toContainText('The model is on this box')
  await shot(page, 'add-hf-done')
})

forEachViewport('add a model: a pull can be stopped and resumed', async ({ page }) => {
  const dialog = await open(page)
  await dialog.getByRole('button', { name: 'Hugging Face' }).click()
  await dialog.getByRole('textbox', { name: 'Repository' }).fill('Qwen/Qwen3-8B-GGUF')
  await dialog.getByRole('button', { name: 'Look up' }).click()
  await dialog.getByRole('button', { name: 'Pull' }).click()
  await dialog.getByRole('button', { name: 'Stop download' }).click()
  await expect(dialog).toContainText('The download was stopped')
  await shot(page, 'add-hf-stopped')
  await dialog.getByRole('button', { name: 'Resume' }).click()
  await expect(dialog.getByTestId('pull-progress')).toBeVisible()
})

forEachViewport('add a model: a failed pull and a pull that ran out of disk say so', async ({ page }) => {
  const dialog = await open(page)
  await dialog.getByRole('button', { name: 'Hugging Face' }).click()
  await dialog.getByRole('textbox', { name: 'Repository' }).fill('mock/flaky')
  await dialog.getByRole('button', { name: 'Look up' }).click()
  await dialog.getByRole('button', { name: 'Pull' }).click()
  await expect(dialog).toContainText('The connection dropped')
  await shot(page, 'add-hf-failed')
  await dialog.getByRole('button', { name: 'Dismiss' }).click()
  const again = await open(page)
  await again.getByRole('button', { name: 'Hugging Face' }).click()
  await again.getByRole('textbox', { name: 'Repository' }).fill('mock/no-disk')
  await again.getByRole('button', { name: 'Look up' }).click()
  await again.getByRole('button', { name: 'Pull' }).click()
  await expect(again).toContainText('not enough disk space')
  await shot(page, 'add-hf-no-disk')
  await fits(page)
})

forEachViewport('add a model: a repository that is missing or empty, and a search', async ({ page }) => {
  const dialog = await open(page)
  await dialog.getByRole('button', { name: 'Hugging Face' }).click()
  await failRoute(page, 'POST', /\/api\/models\/inspect$/, 404)
  await dialog.getByRole('textbox', { name: 'Repository' }).fill('mock/missing')
  await dialog.getByRole('button', { name: 'Look up' }).click()
  await expect(dialog.getByRole('alert').or(dialog.locator('.u-banner'))).toBeVisible()
  await page.unroute(/\/api\/models\/inspect$/)
  await dialog.getByRole('textbox', { name: 'Repository' }).fill('mock/empty')
  await dialog.getByRole('button', { name: 'Look up' }).click()
  await expect(dialog).toContainText('No files to download')
  await dialog.getByRole('textbox', { name: 'Repository' }).fill('qwen')
  await dialog.getByRole('button', { name: 'Look up' }).click()
  await expect(dialog.getByRole('list', { name: 'Search results' }).getByRole('button')).toHaveCount(3)
  await fits(page)
})

forEachViewport('add a model: a catalog row opens the dialog on the catalog and Escape closes the dialog', async ({ page }) => {
  await page.goto('/#slots/models')
  await page.locator('.u-seg-opt').nth(1).click()
  await page.getByRole('button', { name: 'Pull' }).first().click()
  const dialog = page.locator('.u-modal')
  await expect(dialog.getByRole('button', { name: 'Model catalog' })).toHaveAttribute('aria-pressed', 'true')
  await expect(dialog.getByTestId('quant-row').first()).toBeVisible()
  await shot(page, 'add-catalog')
  await fits(page)
  await page.keyboard.press('Escape')
  await expect(dialog).toHaveCount(0)
})
