import { expect, test } from '../fixtures/v2Mock'

test.describe('top bar bell', () => {
  test('a queued approval shows Approve and Deny, and Approve answers it', async ({ page }) => {
    let queue = [{ id: 'ap1', tool: 'slot_delete', args: {}, client_id: 'agent:hermes' }]
    const posted: string[] = []
    await page.route(/\/api\/agent\/approvals(\/.*)?$/, (route) => {
      const req = route.request()
      // The event stream is not mocked here; the bell goes on with the polled list.
      if (new URL(req.url()).pathname.endsWith('/events')) return route.abort()
      if (req.method() === 'POST') {
        posted.push(new URL(req.url()).pathname)
        queue = []
        return route.fulfill({ status: 200, contentType: 'application/json', body: '{}' })
      }
      return route.fulfill({ status: 200, contentType: 'application/json', body: JSON.stringify({ approvals: queue }) })
    })
    await page.goto('/')
    await expect(page.getByTestId('bell-count')).toBeVisible()
    await page.locator('.app-bell-btn').click()
    const row = page.locator('.app-bell-row[data-kind=approval]')
    await expect(row).toContainText('hermes wants slot_delete')
    await expect(row).not.toContainText('agent:')
    await expect(row.getByRole('button', { name: 'Approve' })).toBeVisible()
    await expect(row.getByRole('button', { name: 'Deny' })).toBeVisible()
    await row.getByRole('button', { name: 'Approve' }).click()
    await expect(row).toHaveCount(0)
    expect(posted).toEqual(['/api/agent/approvals/ap1/approve'])
  })
})
