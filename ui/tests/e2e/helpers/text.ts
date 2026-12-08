import { expect, type Page } from '@playwright/test'

const BANNED = [/\brecipes?\b/i, /\brunners?\b/i, /\bHub\b/, /\bpersonas?\b/i, /\bextensions?\b/i, /\bBrain\b/, /Used by/, /Called by/, /\bundefined\b/, /\bNaN\b/]
const STATE_WORDS = ['loaded', 'unloaded', 'loading', 'active', 'ok', 'revoked', 'running', 'queued', 'done', 'failed', 'stopped']

/** The page's visible text holds no banned word, no `undefined` or `NaN`, and no state word inside a list row. */
export async function expectCleanText(page: Page): Promise<void> {
  const { text, rows } = await page.evaluate(() => ({
    text: document.body.innerText,
    rows: [...document.querySelectorAll<HTMLElement>('.u-list-row:not(.u-list-head)')].map((r) => r.innerText),
  }))
  for (const re of BANNED) expect(text, `visible text matches ${re}`).not.toMatch(re)
  for (const row of rows) {
    for (const w of STATE_WORDS) expect(row, `row text holds the state word "${w}"`).not.toMatch(new RegExp(`\\b${w}\\b`, 'i'))
  }
}
