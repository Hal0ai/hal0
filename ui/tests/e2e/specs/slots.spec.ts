import { expect, failRoute, test } from '../fixtures/v2Mock'
import { expectAlignedList } from '../helpers/lists'
import { expectCleanText } from '../helpers/text'
import { forEachViewport } from '../helpers/viewports'

const SLOTS = '.u-list[data-list=slots]'

/** The row whose name cell is exactly `name`; a text match would also catch rows that only mention it. */
const rowOf = (page: import('@playwright/test').Page, list: string, name: string, col = 'slot') =>
  page
    .locator(`.u-list-row[data-list=${list}]`)
    .filter({ has: page.locator(`[data-col=${col}] :is(.u-slotpill, .slots-jack, .slots-profile-name)`, { hasText: new RegExp(`^${name}(Built in|Yours)?$`) }) })

forEachViewport('the slots tab lists the slots', async ({ page }) => {
  await page.goto('/#slots')
  await expect(page.locator(SLOTS).first()).toBeVisible()
  await expectAlignedList(page, 'slots')
  await expectCleanText(page)
})

forEachViewport('the models tab lists the models and the downloads', async ({ page }) => {
  await page.goto('/#slots/models')
  await expect(page.locator('.u-list[data-list=models]')).toBeVisible()
  await expect(page.locator('.u-list[data-list=pulls]')).toBeVisible()
  await expectAlignedList(page, 'models')
  await expectAlignedList(page, 'pulls')
  await expectCleanText(page)
})

forEachViewport('the provider list opens from the models tab', async ({ page }) => {
  await page.goto('/#slots/models')
  await page.locator('.u-seg-opt', { hasText: 'Providers' }).click()
  await expect(page.locator('.u-list[data-list=providers]')).toBeVisible()
  await expectAlignedList(page, 'providers')
  await expectCleanText(page)
})

forEachViewport('the profiles tab lists the profiles', async ({ page }) => {
  await page.goto('/#slots/profiles')
  await expect(page.locator('.u-list[data-list=profiles]')).toBeVisible()
  await expectAlignedList(page, 'profiles')
  await expectCleanText(page)
})

forEachViewport('the backends tab lists the backends', async ({ page }) => {
  await page.goto('/#slots/backends')
  await expect(page.locator('.u-list[data-list=backends]')).toBeVisible()
  await expectAlignedList(page, 'backends')
  await expectCleanText(page)
})

forEachViewport('a slot that is loading shows the busy mark and no row action', async ({ page }) => {
  await page.goto('/#slots')
  const row = rowOf(page, 'slots', 'fast')
  await expect(row.locator('.u-mark-live')).toBeVisible()
  await expect(row.locator('[data-col=state] button')).toHaveCount(0)
})

forEachViewport('a failed slot shows the reason in the mark', async ({ page }) => {
  await page.goto('/#slots')
  const row = rowOf(page, 'slots', 'broken')
  await expect(row.locator('.u-mark-err')).toBeVisible()
  await expect(row.locator('.u-mark')).toHaveAttribute('data-tip', /The model file is missing/)
})

forEachViewport('a slot nothing calls says so in its callers cell', async ({ page }) => {
  await page.goto('/#slots')
  const row = rowOf(page, 'slots', 'scratch')
  await expect(row.locator('[data-col=agents]')).toHaveText('')
  await expect(row.locator('[data-col=agents]')).toHaveAttribute('data-tip', /no callers/)
})

forEachViewport('a swap that does not fit says how much is short', async ({ page }) => {
  await page.goto('/#slots')
  const row = rowOf(page, 'slots', 'agent')
  await row.locator('.slots-acts .u-menu .u-iconbtn').click()
  await page.locator('[role=menuitem]', { hasText: 'Swap' }).click()
  await page.locator('.u-modal [role=radiogroup][aria-label=Model] [role=radio]', { hasText: 'Qwen3 235B A22B' }).click()
  await expect(page.locator('.u-modal')).toContainText('Short by')
  await expect(page.locator('.u-modal button', { hasText: 'Swap' })).toBeDisabled()
})

forEachViewport('a download in progress shows its percentage', async ({ page }) => {
  await page.goto('/#slots/models')
  await expect(page.locator('.u-list[data-list=pulls]')).toContainText('%')
})

forEachViewport('a slot is created, renamed and deleted', async ({ page }) => {
  await page.goto('/#slots')
  await page.locator('header').getByRole('button', { name: 'New slot' }).click()
  await page.locator('.u-modal input').fill('worker')
  await page.locator('.u-modal button', { hasText: 'Create' }).click()
  await expect(page.locator(SLOTS).first()).toContainText('worker')

  const row = rowOf(page, 'slots', 'worker')
  await row.locator('.slots-acts .u-menu .u-iconbtn').click()
  await page.locator('[role=menuitem]', { hasText: 'Rename' }).click()
  await page.locator('.u-modal input').fill('worker-2')
  await page.locator('.u-modal button', { hasText: 'Save' }).click()
  await expect(page.locator(SLOTS).first()).toContainText('worker-2')

  const renamed = rowOf(page, 'slots', 'worker-2')
  await renamed.locator('.slots-acts .u-menu .u-iconbtn').click()
  await page.locator('[role=menuitem]', { hasText: 'Delete' }).click()
  await page.locator('.u-modal button', { hasText: 'Delete' }).click()
  await expect(page.locator(SLOTS).first()).not.toContainText('worker-2')
})

forEachViewport('a profile is duplicated', async ({ page }) => {
  await page.goto('/#slots/profiles')
  const row = rowOf(page, 'profiles', 'agent', 'profile')
  await row.locator('.slots-acts [aria-label=Duplicate]').click()
  await page.locator('.u-modal input').first().fill('agent-copy')
  await page.locator('.u-modal button', { hasText: 'Save' }).click()
  await expect(page.locator('.u-list[data-list=profiles]')).toContainText('agent-copy')
})

forEachViewport('a deleted profile sends its DELETE from the row icon and from More', async ({ page }) => {
  await page.goto('/#slots/profiles')
  for (const [name, via] of [['gone-icon', 'icon'], ['gone-menu', 'menu']] as const) {
    await page.getByRole('button', { name: 'New profile' }).click()
    await page.locator('.u-modal').getByRole('textbox', { name: 'Name' }).fill(name)
    await page.locator('.u-modal button', { hasText: 'Save' }).click()
    const row = rowOf(page, 'profiles', name, 'profile')
    await expect(row).toHaveCount(1)
    if (via === 'icon') await row.locator('.slots-acts [aria-label=Delete]').click()
    else {
      await row.locator('.slots-acts .u-menu .u-iconbtn').click()
      await page.locator('[role=menuitem]', { hasText: 'Delete' }).click()
    }
    const sent = page.waitForRequest((r) => r.method() === 'DELETE' && r.url().endsWith(`/api/profiles/${name}`))
    await page.locator('.u-modal button', { hasText: 'Delete' }).click()
    await sent
    await expect(page.locator('.u-modal')).toHaveCount(0)
    await expect(rowOf(page, 'profiles', name, 'profile')).toHaveCount(0)
  }
})

forEachViewport('a backend is updated', async ({ page }) => {
  await page.goto('/#slots/backends')
  const row = page.locator('.u-list-row[data-list=backends]:not(.u-list-head)').first()
  await row.locator('.slots-acts [aria-label^=Update]').click()
  await expect(page.locator('.u-modal')).toContainText('agent')
  await page.locator('.u-modal button', { hasText: 'Update and restart' }).click()
})

forEachViewport('a failed delete keeps the row', async ({ page }) => {
  await failRoute(page, 'DELETE', /\/api\/slots\//, 500)
  await page.goto('/#slots')
  const row = rowOf(page, 'slots', 'img')
  await row.locator('.slots-acts .u-menu .u-iconbtn').click()
  await page.locator('[role=menuitem]', { hasText: 'Delete' }).click()
  await page.locator('.u-modal button', { hasText: 'Delete' }).click()
  await expect(page.locator('.u-modal')).toContainText('The slot was not deleted.')
  await expect(page.locator(SLOTS).first()).toContainText('img')
})

test('long values stay inside one grid', async ({ page, mock }) => {
  mock.variant = 'long'
  await page.goto('/#slots')
  await expect(page.locator(SLOTS).first()).toBeVisible()
  await expectAlignedList(page, 'slots')
  await expectCleanText(page)
})
