import fs from 'node:fs'
import type { Page } from '@playwright/test'
import { expect, failRoute, installV2Mocks, test } from '../fixtures/v2Mock'

const OUT = '/mnt/mintdev/scratch/next-2.0/fidelity/pass3/chat/final'
const SIZES = { desktop: { width: 1440, height: 900 }, phone: { width: 390, height: 844 } } as const
fs.mkdirSync(OUT, { recursive: true })

async function shot(page: Page, size: string, name: string) {
  await page.waitForTimeout(350)
  await page.screenshot({ path: `${OUT}/${size}-${name}-built.png`, animations: 'disabled', caret: 'hide' })
}
const tryDo = async (fn: () => Promise<unknown>) => { try { await fn() } catch (e) { console.log('SKIP', String(e).split('\n')[0]) } }

for (const [size, vp] of Object.entries(SIZES)) {
  test(`chat views ${size}`, async ({ page, mock }) => {
    mock.variant = 'ic-smart'
    await page.setViewportSize(vp)
    await page.goto('/#chat')
    await page.evaluate(() => document.fonts?.ready)
    await page.waitForTimeout(600)
    await shot(page, size, '01-home')
    const menu = page.locator('.chat-menu button')
    if (await menu.isVisible()) await menu.click()
    await shot(page, size, '02-sessions')
    await page.locator('.chat-sess').first().click()
    await page.waitForTimeout(500)
    await shot(page, size, '03-thread-tree-merge')
    await tryDo(async () => { await page.locator('.chat-reachbtn').click(); await shot(page, size, '04-reach'); await page.keyboard.press('Escape') })
    await tryDo(async () => { await page.locator('.chat-agsw').click(); await shot(page, size, '05-agentmenu'); await page.keyboard.press('Escape') })
    await tryDo(async () => { await page.locator('.chat-pchip').first().click(); await shot(page, size, '06-projectpicker'); await page.keyboard.press('Escape') })
    await tryDo(async () => { await page.locator('.chat-pick-slot').first().click(); await shot(page, size, '07-slotmenu'); await page.keyboard.press('Escape') })
    await tryDo(async () => { await page.locator('textarea').fill('@'); await shot(page, size, '08-mention'); await page.locator('textarea').fill('') })
    await tryDo(async () => { await page.getByRole('button', { name: /attach/i }).first().click(); await shot(page, size, '09-attach'); await page.keyboard.press('Escape') })
    await tryDo(async () => { await page.locator('.chat-crumb, .chat-projtop').first().click(); await shot(page, size, '10-projectmenu'); await page.keyboard.press('Escape') })
    await tryDo(async () => { await page.locator('.chat-route-btn').first().click(); await shot(page, size, '12-routeagent'); await page.keyboard.press('Escape') })
    await tryDo(async () => { await page.locator('button.chat-step-head').first().click(); await shot(page, size, '11-step-open') })
    await expect(page.locator('.chat-col, .chat').first()).toBeVisible()
  })
}

const IC = ['ic-live', 'ic-ask', 'ic-swap', 'ic-manual', 'ic-smart', 'ic-escalated'] as const
for (const [size, vp] of Object.entries(SIZES)) {
  for (const v of IC) {
    test(`delegation ${v} ${size}`, async ({ page, mock }) => {
      await installV2Mocks(page, mock, v)
      // No merge yet is a real 404 of the gate; say so, so the console guard expects the browser's line.
      if (v === 'ic-live' || v === 'ic-ask' || v === 'ic-swap') await failRoute(page, 'GET', /\/merge-request$/, 404)
      await page.setViewportSize(vp)
      await page.goto('/#chat')
      await page.evaluate(() => document.fonts?.ready)
      await page.waitForTimeout(500)
      const menu = page.locator('.chat-menu button')
      if (await menu.isVisible()) await menu.click()
      await page.locator('.chat-sess').first().click()
      await page.waitForTimeout(700)
      await page.locator('.chat-col, .chat-thread, .chat-scroll').first().evaluate((e) => { e.scrollTop = e.scrollHeight }).catch(() => undefined)
      await shot(page, size, v)
    })
  }
}
