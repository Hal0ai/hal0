/**
 * Capture helpers for the website screenshot set. Every shot runs against the
 * v2 mock fixtures the e2e suite uses, so the set is the same on every machine.
 * `shoot()` waits for the page to settle and writes a PNG into docs/screenshots/.
 */
import fs from 'node:fs'
import path from 'node:path'
import { fileURLToPath } from 'node:url'

import type { Page } from '@playwright/test'

import { expect, test } from '../../tests/e2e/fixtures/v2Mock'

const HERE = path.dirname(fileURLToPath(import.meta.url))
export const OUT_DIR = process.env.SHOT_OUT || path.resolve(HERE, '../../../docs/screenshots')

export const WIDE = { width: 1440, height: 900 }
export const PHONE = { width: 390, height: 844 }

/** Every area and its tabs, as the hash routes the shell serves. */
export const AREAS: Array<[string, string[]]> = [
  ['chat', ['']],
  ['agents', ['']],
  ['slots', ['slots', 'models', 'backends']],
  ['memory', ['overview', 'memories', 'knowledge']],
  ['activity', ['now', 'usage', 'events', 'logs', 'runs']],
  ['settings', ['']],
]

/** Size budget per image: an image over it fails its test so it gets cropped, not recompressed. */
export const MAX_PNG_BYTES = 1.5 * 1024 * 1024

export { expect, test }

export async function open(page: Page, hash: string, viewport = WIDE): Promise<void> {
  await page.setViewportSize(viewport)
  await page.goto(`/${hash}`)
  await page.evaluate(() => document.fonts?.ready)
  await page.waitForLoadState('networkidle').catch(() => {})
  await page.waitForTimeout(500)
}

export async function shoot(page: Page, name: string): Promise<string> {
  fs.mkdirSync(OUT_DIR, { recursive: true })
  const file = path.join(OUT_DIR, `${name}.png`)
  await page.screenshot({ path: file, animations: 'disabled', caret: 'hide' })
  const size = fs.statSync(file).size
  if (size > MAX_PNG_BYTES) throw new Error(`${name}.png is over the ${MAX_PNG_BYTES / 1024 / 1024} MB budget: crop it`)
  return file
}
