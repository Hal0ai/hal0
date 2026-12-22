import { readFileSync } from 'node:fs'
import { join } from 'node:path'
import { fileURLToPath } from 'node:url'
import { expect, test } from '@playwright/test'

// The consent page is server markup with no script. The fixture holds that markup; the CSS is
// `src/consent/consent.css` with its imports inlined, as the dev server under test compiles it.
const ROOT = join(fileURLToPath(new URL('.', import.meta.url)), '..', '..', '..')
const FIXTURE = readFileSync(join(ROOT, 'src', 'consent', 'consent.fixture.html'), 'utf8')
const CSS_PATH = '/src/consent/consent.css?direct'

test.describe('the consent page', () => {
  test.beforeEach(async ({ page, request }) => {
    const css = await request.get(CSS_PATH, { headers: { accept: 'text/css' } })
    expect(css.headers()['content-type']).toContain('text/css')
    const body = await css.text()
    expect(body).toContain('.consent-form')
    await page.route('**/consent.css', (route) => route.fulfill({ contentType: 'text/css', body }))
    await page.route('**/consent-fixture', (route) => route.fulfill({ contentType: 'text/html', body: FIXTURE }))
  })

  test('consent form shows client name, agent, kind, label, model switch, allow and deny', async ({ page }) => {
    await page.goto('/consent-fixture')
    await expect(page.getByText('Claude Code').first()).toBeVisible()
    await expect(page.locator('strong', { hasText: 'claude-code' }).first()).toBeVisible()
    await expect(page.getByLabel('Label')).toHaveValue('laptop')
    await expect(page.getByLabel('Model key')).toBeVisible()
    await expect(page.getByRole('button', { name: 'Allow' })).toBeVisible()
    await expect(page.getByRole('button', { name: 'Deny' })).toBeVisible()
  })

  test.describe('without scripting', () => {
    test.use({ javaScriptEnabled: false })
    test('works with scripting disabled', async ({ page }) => {
      await page.goto('/consent-fixture')
      await page.getByLabel('Model key').check()
      await expect(page.getByLabel('Model key')).toBeChecked()
      await expect(page.getByRole('button', { name: 'Allow' })).toBeEnabled()
    })
  })

  test('no request leaves the origin', async ({ page, baseURL }) => {
    const off: string[] = []
    page.on('request', (r) => {
      if (baseURL && !r.url().startsWith('data:') && new URL(r.url()).origin !== new URL(baseURL).origin) off.push(r.url())
    })
    await page.goto('/consent-fixture')
    await page.waitForLoadState('networkidle')
    expect(off).toEqual([])
  })

  test('fits 390 wide with no sideways scroll', async ({ page }) => {
    await page.setViewportSize({ width: 390, height: 844 })
    await page.goto('/consent-fixture')
    const over = await page.evaluate(() => document.documentElement.scrollWidth - document.documentElement.clientWidth)
    expect(over).toBeLessThanOrEqual(0)
  })
})
