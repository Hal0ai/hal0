import type { Page } from '@playwright/test'
import { emitRunEvents, expect, failRoute } from '../fixtures/v2Mock'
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

forEachViewport('a second message shows both asks and continues the first run', async ({ page }) => {
  const bodies: Record<string, unknown>[] = []
  page.on('request', (r) => {
    if (r.method() === 'POST' && /\/api\/runs$/.test(new URL(r.url()).pathname)) bodies.push(r.postDataJSON())
  })
  await page.goto('/#chat')
  await page.locator('textarea').fill('Say hello')
  await page.keyboard.press('Enter')
  await expect(page.locator('.chat-turn-user').last()).toContainText('Say hello')
  await waitForSse(page, '/events')
  const runId = await page.evaluate(() => Object.keys((window as unknown as { __sseStreams: Record<string, unknown> }).__sseStreams).map((u) => u.match(/\/api\/runs\/([^/]+)\/events/)?.[1]).find(Boolean) as string)
  await emitRunEvents(page, runId, [
    { seq: 0, type: 'text.delta', run_id: runId, text: 'Hello there' },
    { seq: 1, type: 'run.completed', run_id: runId, output: 'Hello there' },
  ])
  await expect(page.locator('.chat-text').last()).toContainText('Hello there')
  await page.locator('textarea').fill('And again')
  await page.keyboard.press('Enter')
  await expect(page.locator('.chat-turn-user')).toHaveCount(2)
  await expect(page.locator('.chat-text').first()).toContainText('Hello there')
  expect(bodies[0]).not.toHaveProperty('continues')
  expect(bodies[1]).toMatchObject({ continues: runId })
})

forEachViewport('a refused message shows the refusal under the thread', async ({ page }) => {
  await failRoute(page, 'POST', /\/api\/runs$/, 422)
  await page.goto('/#chat')
  await page.locator('textarea').fill('Say hello')
  await page.keyboard.press('Enter')
  await expect(page.locator('.chat-error[role="alert"]')).toBeVisible()
})

forEachViewport('a message sent before the answer ends keeps both answers and lists the conversation', async ({ page }) => {
  const bodies: Record<string, unknown>[] = []
  page.on('request', (r) => {
    if (r.method() === 'POST' && /\/api\/runs$/.test(new URL(r.url()).pathname)) bodies.push(r.postDataJSON())
  })
  await failRoute(page, 'GET', /\/api\/chat\/sessions$/, 404)
  await page.goto('/#chat')
  await page.locator('textarea').fill('Say hello')
  await page.keyboard.press('Enter')
  await waitForSse(page, '/events')
  const runId = await page.evaluate(() => Object.keys((window as unknown as { __sseStreams: Record<string, unknown> }).__sseStreams).map((u) => u.match(/\/api\/runs\/([^/]+)\/events/)?.[1]).find(Boolean) as string)
  await emitRunEvents(page, runId, [{ seq: 0, type: 'text.delta', run_id: runId, text: 'Hello there' }])
  // The answer is not over, so a second message steers it; it does not start a run.
  await expect(page.locator('.chat-live')).toContainText('Working')
  const steers: string[] = []
  page.on('request', (r) => {
    if (r.method() === 'POST' && /\/api\/runs\/[^/]+\/steer$/.test(new URL(r.url()).pathname)) steers.push(r.url())
  })
  await page.locator('textarea').fill('And again')
  await page.keyboard.press('Enter')
  await expect(page.locator('.chat-steered-row')).toContainText('And again')
  expect(steers).toHaveLength(1)
  expect(bodies).toHaveLength(1)
  await emitRunEvents(page, runId, [
    { seq: 1, type: 'run.completed', run_id: runId, output: 'Hello there' },
    { seq: 2, type: 'run.state', run_id: runId, run: { id: runId, parent_id: null, root_id: runId, agent: 'hermes', project: null, slot: 'agent', task: 'x', writes: false, state: 'done', started_at: null, ended_at: null } },
  ])
  // Once it is over, the next message continues the conversation.
  await page.locator('textarea').fill('One more')
  await page.keyboard.press('Enter')
  await expect.poll(() => bodies.length).toBe(2)
  expect(bodies[1]).toMatchObject({ continues: runId })
  await expect(page.locator('.chat-text').first()).toContainText('Hello there')
  const drawerButton = page.getByRole('button', { name: 'Conversations' })
  if (await drawerButton.isVisible()) await drawerButton.click()
  await expect(page.locator('[data-list="sessions"] .chat-srow')).toHaveCount(1)
  await expect(page.getByText('This part is not built yet')).toHaveCount(0)
})
