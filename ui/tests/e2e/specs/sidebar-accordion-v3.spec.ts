/**
 * sidebar-accordion-v3 — sidebar nav accordion + bottom Services launch zone.
 *
 * Two behaviours pinned here:
 *
 *  1. Accordion — parent rows with sub-links (one per page tab: Slots ▸
 *     Inference/Image Gen/Endpoints/Runner Images/Stacks, Models ▸ Inference/
 *     Image/Providers/Profiles, Benchmarks ▸ Roster/Runs/Evals/Run Queue,
 *     Agents ▸ Overview/Memory/MCP, Settings ▸ its sections) start COLLAPSED. The sub-links don't render until the parent is
 *     opened (via its caret), and the section you navigate into auto-expands.
 *     This is the "sub-links don't show until their parent is clicked"
 *     contract.
 *
 *  2. Services zone — a separate group pinned to the sidebar bottom, fenced off
 *     from the app/config nav above. Holds Kanban (internal #board) plus the
 *     external OpenWebUI + Hermes shortcuts. The external links are resolved by
 *     GET /api/config/urls, whose backend derives the hostname from the request
 *     so they work on every install; each row is gated by its *_enabled flag.
 */
import { test, expect, json } from '../fixtures/apiMock'

const FIVE_S = 5_500

// Mock /api/config/urls with both external services enabled so all three
// Services rows render with install-derived hrefs.
async function mockConfigUrls(page: import('@playwright/test').Page) {
  await page.route('**/api/config/urls', (route) =>
    json(route, {
      api: 'http://hal0.example:8080',
      openwebui: 'http://hal0.example:3001',
      openwebui_ip: 'http://192.0.2.10:3001',
      openwebui_enabled: true,
      hermes: 'http://hal0.example:9119',
      hermes_enabled: true,
      comfyui: 'http://hal0.example:8188',
    }),
  )
}

test.describe('sidebar accordion', () => {
  test('Slots/Agents sub-links are hidden until the parent is expanded', async ({ page }) => {
    await page.goto('/#dashboard')
    const sb = page.locator('.sidebar')
    await expect(sb.locator('[data-testid="nav-slots"]')).toBeVisible({ timeout: FIVE_S })

    // Collapsed by default on an unrelated route — sub-links absent.
    await expect(sb.locator('[data-testid="nav-slots-endpoints"]')).toHaveCount(0)
    await expect(sb.locator('[data-testid="nav-slots-runner-images"]')).toHaveCount(0)
    await expect(sb.locator('[data-testid="nav-mcp"]')).toHaveCount(0)

    // Expand Slots via its caret → its sub-links appear; Agents stays closed.
    await sb.locator('[data-testid="nav-slots-toggle"]').click()
    await expect(sb.locator('[data-testid="nav-slots-endpoints"]')).toBeVisible()
    await expect(sb.locator('[data-testid="nav-slots-runner-images"]')).toBeVisible()
    await expect(sb.locator('[data-testid="nav-mcp"]')).toHaveCount(0)

    // Collapse again — sub-links go away.
    await sb.locator('[data-testid="nav-slots-toggle"]').click()
    await expect(sb.locator('[data-testid="nav-slots-endpoints"]')).toHaveCount(0)
  })

  test('navigating into a section auto-expands it', async ({ page }) => {
    // Deep-link straight to a Slots sub-route: the parent must auto-open so the
    // active sub-link is visible without a manual toggle.
    await page.goto('/#slots/endpoints')
    const sb = page.locator('.sidebar')
    await expect(sb.locator('[data-testid="nav-slots-endpoints"]')).toBeVisible({ timeout: FIVE_S })
    await expect(sb.locator('[data-testid="nav-slots-runner-images"]')).toBeVisible()
  })

  test('Models hosts the Profiles sub-link (runner-catalogue-v2 IA)', async ({ page }) => {
    await page.goto('/#models/profiles')
    const sb = page.locator('.sidebar')
    // Auto-expanded because the route is inside the Models section.
    await expect(sb.locator('[data-testid="nav-models-profiles"]')).toBeVisible({ timeout: FIVE_S })
  })
})

test.describe('sidebar tab sub-links', () => {
  test('every Slots tab has a sub-link, and the default tab owns bare #slots', async ({ page }) => {
    await page.goto('/#slots')
    const sb = page.locator('.sidebar')
    const inference = sb.locator('[data-testid="nav-slots-inference"]')
    await expect(inference).toBeVisible({ timeout: FIVE_S })
    await expect(inference).toHaveAttribute('aria-current', 'page')
    for (const id of ['image', 'endpoints', 'runner-images', 'stacks']) {
      await expect(sb.locator(`[data-testid="nav-slots-${id}"]`)).toBeVisible()
    }

    // The sub-link switches the page tab ...
    await sb.locator('[data-testid="nav-slots-image"]').click()
    await expect(page).toHaveURL(/#slots\/image$/)
    await expect(page.getByRole('tab', { name: /Image Gen/ })).toHaveAttribute('aria-selected', 'true')
    await expect(sb.locator('[data-testid="nav-slots-image"]')).toHaveAttribute('aria-current', 'page')
    await expect(inference).not.toHaveAttribute('aria-current', 'page')

    // ... and clicking the in-page tab moves the sidebar highlight with it.
    await page.getByRole('tab', { name: /Inference/ }).click()
    await expect(page).toHaveURL(/#slots\/inference$/)
    await expect(inference).toHaveAttribute('aria-current', 'page')
  })

  test('Models tabs are deep-linkable from the sidebar', async ({ page }) => {
    await page.goto('/#models/providers')
    const sb = page.locator('.sidebar')
    await expect(sb.locator('[data-testid="nav-models-providers"]')).toHaveAttribute('aria-current', 'page', { timeout: FIVE_S })
    await expect(page.getByRole('tab', { name: /Providers/ })).toHaveAttribute('aria-selected', 'true')
    await sb.locator('[data-testid="nav-models-image"]').click()
    await expect(page.getByRole('tab', { name: /Image \/ ComfyUI/ })).toHaveAttribute('aria-selected', 'true')
  })

  test('Benchmarks tabs are deep-linkable from the sidebar', async ({ page }) => {
    await page.goto('/#benchmarks/evals')
    const sb = page.locator('.sidebar')
    await expect(sb.locator('[data-testid="nav-benchmarks-evals"]')).toHaveAttribute('aria-current', 'page', { timeout: FIVE_S })
    await expect(page.getByRole('tab', { name: /Evals/ })).toHaveAttribute('aria-selected', 'true')
    await page.getByRole('tab', { name: /Run Queue/ }).click()
    await expect(page).toHaveURL(/#benchmarks\/queue$/)
    await expect(sb.locator('[data-testid="nav-benchmarks-queue"]')).toHaveAttribute('aria-current', 'page')
  })

  test('Agents has an Overview sub-link; Settings has none (its pages are listed in the page)', async ({ page }) => {
    await page.goto('/#agent')
    const sb = page.locator('.sidebar')
    await expect(sb.locator('[data-testid="nav-agent-overview"]')).toHaveAttribute('aria-current', 'page', { timeout: FIVE_S })
    await expect(sb.locator('[data-testid="nav-mcp"]')).toBeVisible()

    await page.goto('/#settings/updates')
    await expect(page.locator('.settings-nav .nav-item.active')).toHaveText('Updates')
    await expect(sb.locator('[data-testid="nav-settings"]')).toHaveAttribute('aria-current', 'page')
    await expect(sb.locator('[data-testid^="nav-settings-"]')).toHaveCount(0)
  })
})

test.describe('sidebar Services zone', () => {
  test('holds the internal Kanban option + install-derived OpenWebUI/Hermes links', async ({ page }) => {
    await mockConfigUrls(page)
    await page.goto('/#dashboard')
    const svc = page.locator('.sb-services')
    await expect(svc).toBeVisible({ timeout: FIVE_S })

    // Kanban is the only in-app option here — an internal #board route, not an
    // external <a> — followed by the external OpenWebUI/Hermes links whose
    // hrefs come straight from the backend-resolved config.
    await expect(svc.locator('[data-testid="svc-board"]')).toContainText('Kanban')
    await expect(svc.locator('[data-testid="svc-openwebui"]')).toHaveAttribute(
      'href',
      'http://hal0.example:3001',
    )
    await expect(svc.locator('[data-testid="svc-openwebui-ip"]')).toHaveAttribute('href', 'http://192.0.2.10:3001')
    await expect(svc.locator('[data-testid="svc-openwebui-ip"]')).toContainText("Can't reach it? Try the IP link")
    await expect(svc.locator('[data-testid="svc-hermes"]')).toHaveAttribute(
      'href',
      'http://hal0.example:9119',
    )
    // External links open in a new tab safely.
    await expect(svc.locator('[data-testid="svc-openwebui"]')).toHaveAttribute('target', '_blank')
    await expect(svc.locator('[data-testid="svc-openwebui"]')).toHaveAttribute('rel', /noopener/)
  })

  test('behind a proxy with no Open WebUI address the OpenWebUI row is a hint that opens Settings ▸ Network, not a dead link', async ({
    page,
  }) => {
    await page.route('**/api/config/urls', (route) =>
      json(route, {
        api: 'https://hal0.example',
        openwebui: '',
        openwebui_ip: '',
        openwebui_enabled: true,
        openwebui_reason: 'proxy_needs_public_url',
        hermes: '',
        hermes_enabled: false,
        comfyui: '',
        comfyui_ip: '',
        comfyui_reason: 'proxy_needs_public_url',
      }),
    )
    await page.goto('/#dashboard')
    const svc = page.locator('.sb-services')
    await expect(svc).toBeVisible({ timeout: FIVE_S })

    await expect(svc.locator('[data-testid="svc-openwebui"]')).toHaveCount(0)
    const hint = svc.locator('[data-testid="svc-openwebui-hint"]')
    await expect(hint).toContainText('Set the Open WebUI address in Settings → Network')
    // #4185: the row leads to the page that stores the address.
    await expect(hint).toHaveAttribute('href', '#settings/network')
  })

  test('sidebar Services Kanban option routes to the Operator Board', async ({ page }) => {
    await page.goto('/#dashboard')
    await page.locator('[data-testid="svc-board"]').click()
    await expect(page).toHaveURL(/#board/)
    await expect(page.locator('[data-testid="board-view"]')).toBeVisible({ timeout: FIVE_S })
  })

  test('disabled services are omitted (no host:port fallback leaks)', async ({ page }) => {
    // hermes disabled (loopback-only, no public URL) → its row must not render;
    // OpenWebUI enabled → its row stays.
    await page.route('**/api/config/urls', (route) =>
      json(route, {
        api: 'http://hal0.example:8080',
        openwebui: 'http://hal0.example:3001',
        openwebui_enabled: true,
        hermes: '',
        hermes_enabled: false,
        comfyui: 'http://hal0.example:8188',
      }),
    )
    await page.goto('/#dashboard')
    const svc = page.locator('.sb-services')
    await expect(svc).toBeVisible({ timeout: FIVE_S })
    await expect(svc.locator('[data-testid="svc-openwebui"]')).toBeVisible()
    await expect(svc.locator('[data-testid="svc-hermes"]')).toHaveCount(0)
  })
})
