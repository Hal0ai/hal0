import { expect, failRoute, test } from '../fixtures/v2Mock'

test('a plugin route that answers 404 is never shown as all-ok', async ({ page }) => {
  await failRoute(page, 'GET', /\/api\/agents\/[^/]+\/plugin-health$/, 404)
  await page.goto('/#activity')
  const strip = page.locator('.ac-plugin')
  await expect(strip).toBeVisible()
  await expect(strip).not.toContainText('All five pieces answer')
  await expect(strip.locator('.ac-plugin-line')).toContainText(/No agent has reported yet|Not reported yet/)
})

test('opening chat asks for no run when the conversation has none', async ({ page }) => {
  const runCalls: string[] = []
  page.on('request', (r) => {
    const p = new URL(r.url()).pathname
    if (p.startsWith('/api/runs/') && /^\/api\/runs\/(\/|$)|\/api\/runs\/\/(tree|approvals)/.test(p)) runCalls.push(p)
  })
  await page.goto('/#chat')
  await page.waitForTimeout(500)
  expect(runCalls).toEqual([])
})

test('a bank of 147 memories loads the rest on request', async ({ page }) => {
  const row = (i: number) => ({ id: `big-${i}`, text: `Memory number ${i}`, fact_type: 'world', mentioned_at: '2026-12-08T09:00:00Z', tags: [], context: 'hal0' })
  const all = Array.from({ length: 147 }, (_, i) => row(i))
  await page.route(/\/api\/memory\/banks\/[^/]+\/memories(\?.*)?$/, (route) => {
    const u = new URL(route.request().url())
    const limit = Number(u.searchParams.get('limit') ?? 100)
    const offset = Number(u.searchParams.get('offset') ?? 0)
    return route.fulfill({ status: 200, contentType: 'application/json', body: JSON.stringify({ items: all.slice(offset, offset + limit), total: all.length, limit, offset }) })
  })
  await page.goto('/#memory/memories')
  await expect(page.locator('.mm-count[aria-live]').first()).toHaveText('100 of 147 shown')
  await expect(page.locator('.mm-pager .mm-count[aria-live]')).toHaveText('1–10 of 100')
  await page.locator('.mm-more button').click()
  await expect(page.locator('.mm-pager .mm-count[aria-live]')).toHaveText('1–10 of 147') // ten to a page: the header row plus ten
  await expect(page.locator('.u-list[data-list="memories"] .u-list-row')).toHaveCount(11)
  await expect(page.locator('.mm-count[aria-live]').first()).toHaveText('147')
  await expect(page.locator('.mm-more')).toHaveCount(0)
})
