// The status line of a turn: one case per state, in the chat mock.
import type { Page } from '@playwright/test'
import { emitRunEvents, expect, test } from '../fixtures/v2Mock'
import { waitForSse } from '../fixtures/sseHarness'
import { expectNoSidewaysScroll } from '../helpers/lists'
import { forEachViewport } from '../helpers/viewports'

const STATUS = '.chat-status'

async function send(page: Page): Promise<string> {
  await page.goto('/#chat')
  await page.locator('textarea').fill('Tidy the landing page')
  await page.keyboard.press('Enter')
  await waitForSse(page, '/events')
  return page.evaluate(
    () =>
      Object.keys((window as unknown as { __sseStreams: Record<string, unknown> }).__sseStreams)
        .map((u) => u.match(/\/api\/runs\/([^/]+)\/events/)?.[1])
        .find(Boolean) as string,
  )
}

const view = (runId: string, state: string) => ({
  id: runId, parent_id: null, root_id: runId, agent: 'hal0', install_id: 'inst-1', project: null, slot: 'agent',
  task: 'Tidy the landing page', writes: false, state, started_at: null, ended_at: null, rich: true,
})

forEachViewport('the status line shows a run that is working, with a timer', async ({ page }) => {
  const runId = await send(page)
  await expect(page.locator(STATUS)).toContainText('Thinking for')
  await emitRunEvents(page, runId, [{ seq: 1, type: 'tool.started', run_id: runId, tool_id: 't1', name: 'read_file', summary: 'read the page' }])
  await expect(page.locator(STATUS)).toContainText('Running the tool read_file for')
  await emitRunEvents(page, runId, [
    { seq: 2, type: 'tool.completed', run_id: runId, tool_id: 't1', duration_ms: 90, ok: true },
    { seq: 3, type: 'text.delta', run_id: runId, text: 'Here is the page' },
  ])
  await expect(page.locator(STATUS)).toContainText('Writing the answer')
  await emitRunEvents(page, runId, [{ seq: 4, type: 'run.completed', run_id: runId, output: 'Here is the page' }])
  await expect(page.locator(STATUS)).toContainText('Finished in')
  await expectNoSidewaysScroll(page)
})

forEachViewport('the status line says a run waits for its slot, and for how long', async ({ page, mock }) => {
  mock.startAs = { state: 'queued', queue_reason: 'the agent slot is busy with another run' }
  await send(page)
  await expect(page.locator(STATUS)).toContainText('Waiting: the agent slot is busy with another run. Waited')
  await expectNoSidewaysScroll(page)
})

forEachViewport('the status line says the slot is switching its model', async ({ page, mock }) => {
  mock.startAs = { state: 'queued-for-swap' }
  await send(page)
  await expect(page.locator(STATUS)).toContainText('slot is switching its model')
})

forEachViewport('the status line says a run waits for approval', async ({ page }) => {
  const runId = await send(page)
  await emitRunEvents(page, runId, [{ seq: 1, type: 'run.state', run_id: runId, run: view(runId, 'waiting-approval') }])
  await expect(page.locator(STATUS)).toContainText('Waiting for your approval')
})

forEachViewport('the status line says a run failed and what to do', async ({ page }) => {
  const runId = await send(page)
  await emitRunEvents(page, runId, [{ seq: 1, type: 'run.state', run_id: runId, run: view(runId, 'failed') }])
  await expect(page.locator(STATUS)).toContainText('The run failed. Send the message again')
})

forEachViewport('the status line says a run was stopped', async ({ page }) => {
  const runId = await send(page)
  await emitRunEvents(page, runId, [{ seq: 1, type: 'run.state', run_id: runId, run: view(runId, 'cancelled') }])
  await expect(page.locator(STATUS)).toContainText('Stopped')
})

forEachViewport('a quiet run says so and offers Stop', async ({ page }) => {
  await page.clock.install()
  const runId = await send(page)
  await emitRunEvents(page, runId, [{ seq: 1, type: 'text.delta', run_id: runId, text: 'Start' }])
  await expect(page.locator(STATUS)).toContainText('Writing the answer')
  await page.clock.fastForward(60_000)
  await expect(page.locator(STATUS)).toContainText('Nothing new from the agent')
  await expect(page.locator(STATUS).getByRole('button', { name: 'Stop the run' })).toBeVisible()
  await expectNoSidewaysScroll(page)
})

test.describe('markdown in a reply', () => {
  forEachViewport('a reply with a table, a callout and code draws cleanly', async ({ page }) => {
    const runId = await send(page)
    const text = '## Slots\n\n| Slot | Model | State |\n|:--|:--|--:|\n| agent | Qwen3.8-27B | loaded |\n| code | a-very-long-model-name-that-has-to-wrap-inside-its-cell-without-pushing-the-page | idle |\n\n> [!WARNING]\n> The code slot restarts.\n\n```bash\nhal0 slots\n```\n'
    await emitRunEvents(page, runId, [
      { seq: 1, type: 'text.delta', run_id: runId, text },
      { seq: 2, type: 'run.completed', run_id: runId, output: text },
    ])
    await expect(page.locator('.chat-table')).toBeVisible()
    await expect(page.locator('.chat-callout-warning')).toBeVisible()
    await expect(page.locator('.chat-codebox')).toBeVisible()
    await expectNoSidewaysScroll(page)
    await page.locator('.chat-text').last().screenshot({ path: `test-results/chat-markdown-${page.viewportSize()?.width}.png` })
  })
})
