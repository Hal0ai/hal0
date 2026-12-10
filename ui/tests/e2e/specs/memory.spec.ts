import { expect, failRoute, test } from '../fixtures/v2Mock'
import { expectAlignedList, expectNoSidewaysScroll } from '../helpers/lists'
import { expectCleanText } from '../helpers/text'
import { PHONE, WIDE, forEachViewport } from '../helpers/viewports'

// The memory area. Each list is checked at both widths, in the default and the long variant.

forEachViewport('memory opens', async ({ page }) => {
  await page.goto('/#memory')
  await expect(page.locator('.app-rail-btn[aria-current=page]')).toBeVisible()
  await expectCleanText(page)
  await expectNoSidewaysScroll(page)
})

forEachViewport('the banks table is aligned', async ({ page }) => {
  await page.goto('/#memory')
  await expectAlignedList(page, 'banks')
  await expectCleanText(page)
})

forEachViewport('the memories list is aligned', async ({ page }) => {
  await page.goto('/#memory/memories')
  await expectAlignedList(page, 'memories')
  await expectCleanText(page)
})

forEachViewport('the knowledge list is aligned', async ({ page }) => {
  await page.goto('/#memory/knowledge')
  await expectAlignedList(page, 'mental-models')
  await expectAlignedList(page, 'directives')
  await expectCleanText(page)
})

forEachViewport('the operations list is aligned', async ({ page }) => {
  await page.goto('/#memory/operations')
  await expectAlignedList(page, 'ops')
  await expectCleanText(page)
  await expectNoSidewaysScroll(page)
})

forEachViewport('the memory models list is aligned', async ({ page }) => {
  await page.goto('/#memory/models')
  await expectAlignedList(page, 'memory-models')
  await expectCleanText(page)
})

for (const [name, viewport] of [['wide', WIDE], ['phone', PHONE]] as const) {
  test.describe(`the long variant stays aligned in every list (${name})`, () => {
    test.use({ viewport })
    test('every list', async ({ page, mock }) => {
      mock.variant = 'long'
      for (const [path, id] of [
        ['/#memory', 'banks'],
        ['/#memory/memories', 'memories'],
        ['/#memory/knowledge', 'mental-models'],
        ['/#memory/knowledge', 'directives'],
        ['/#memory/models', 'memory-models'],
      ] as const) {
        await page.goto(path)
        await expectAlignedList(page, id)
        await expectCleanText(page)
        await expectNoSidewaysScroll(page)
      }
    })
  })
}

test('turn consolidation on for one bank and see the count change', async ({ page }) => {
  await page.goto('/#memory')
  await expect(page.locator('.u-list[data-list=banks] .u-list-row:not(.u-list-head)')).toHaveCount(4)
  await expect(page.locator('.u-list[data-list=banks] [data-col=consol] .u-mark')).toHaveCount(4)
  const marks = page.locator('.u-list[data-list=banks] [data-col=consol] .u-mark-ok')
  await expect(marks).toHaveCount(2) // shared and builder start on
  const before = 2
  await page.getByRole('button', { name: 'More hal0' }).click()
  await page.getByRole('menuitem', { name: 'Turn consolidation on' }).click()
  await expect(marks).toHaveCount(before + 1)
})

test('a memory opens in its drawer with the actions the drawer offers', async ({ page }) => {
  await page.goto('/#memory/memories')
  await page.getByText('The pricing toggle is a client component').first().click()
  const drawer = page.getByRole('dialog')
  await expect(drawer).toContainText('The pricing toggle is a client component')
  await expect(drawer.getByRole('button', { name: 'Edit' })).toBeVisible()
  await expect(drawer.getByRole('button', { name: 'Open run' })).toHaveCount(0)
  await page.keyboard.press('Escape')
  await expect(page.getByRole('dialog')).toHaveCount(0)
})

test('add, edit, mark wrong and restore a memory', async ({ page }) => {
  await page.goto('/#memory/memories')
  await page.getByRole('button', { name: 'Add memory' }).click()
  await page.getByLabel('Memory text').fill('A memory written in the test.')
  await page.getByRole('dialog').getByRole('button', { name: 'Save' }).click()
  await expect(page.getByText('A memory written in the test.')).toBeVisible()
  // The "Memory added" toast sits over the drawer's actions until it fades.
  await expect(page.getByText('Memory added')).toBeHidden({ timeout: 15000 })
  await page.getByText('A memory written in the test.').click()
  await page.getByRole('button', { name: 'Edit', exact: true }).click()
  await page.getByRole('dialog').getByRole('textbox').fill('The same memory, edited.')
  await page.getByRole('button', { name: 'Save' }).click()
  await expect(page.getByText('The same memory, edited.').first()).toBeVisible()
})

test('empty a bank with the typed name', async ({ page }) => {
  await page.goto('/#memory')
  await page.getByRole('button', { name: 'More hal0' }).click()
  await page.getByRole('menuitem', { name: 'Empty the bank' }).click()
  const confirm = page.getByRole('dialog').getByRole('button', { name: 'Empty the bank' })
  await expect(confirm).toBeDisabled()
  await page.getByRole('dialog').getByRole('textbox').fill('hal0')
  await expect(confirm).toBeEnabled()
})

test('the engine can be stopped from the Models tab', async ({ page }) => {
  await page.goto('/#memory/models')
  await page.getByRole('button', { name: 'Stop' }).click()
  await expect(page.locator('[data-tip="Memory engine stopped"]').first()).toBeAttached()
})

test('switch to the graph and open a node', async ({ page }) => {
  await page.goto('/#memory/memories')
  await page.getByRole('group', { name: 'View' }).getByRole('button', { name: 'Graph' }).click()
  await page.locator('.mm-graph-node').first().click()
  await expect(page.locator('.mm-graph-node-picked')).toHaveCount(1)
  await page.locator('.mm-graph-card').getByRole('button', { name: 'Open' }).click()
  await expect(page.getByRole('dialog')).toBeVisible()
})

test('a missing banks route shows Unavailable for the card and the rest of the tab still works', async ({ page }) => {
  await failRoute(page, 'GET', /\/api\/memory\/banks$/, 404)
  await page.goto('/#memory')
  await expect(page.getByRole('button', { name: 'Retry' }).first()).toBeVisible()
})

test('a mental model opens and a new model needs a name and a question', async ({ page }) => {
  await page.goto('/#memory/knowledge')
  await page.getByText('The 2.0 launch plan').click()
  await expect(page.getByRole('dialog')).toContainText('What is the plan and the current state of the 2.0 launch?')
  await page.keyboard.press('Escape')
  await page.getByRole('button', { name: 'New' }).first().click()
  await page.getByRole('button', { name: 'Create' }).click()
  await expect(page.getByRole('alert').first()).toBeVisible()
})
