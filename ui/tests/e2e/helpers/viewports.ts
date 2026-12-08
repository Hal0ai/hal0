import type { Page } from '@playwright/test'
import { test } from '../fixtures/v2Mock'

export const WIDE = { width: 1440, height: 900 }
export const PHONE = { width: 390, height: 844 }

/** Register `body` once at 1440x900 and once at 390x844. */
export function forEachViewport(title: string, body: (args: { page: Page }) => Promise<void>): void {
  for (const [name, viewport] of [['wide', WIDE], ['phone', PHONE]] as const) {
    test.describe(`${title} (${name})`, () => {
      test.use({ viewport })
      test(title, async ({ page }) => body({ page }))
    })
  }
}
