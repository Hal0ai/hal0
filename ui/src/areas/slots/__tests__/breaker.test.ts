import { describe, expect, it } from 'vitest'
import { breakerChip } from '../breaker'
import { slotRows, stateTip } from '../rows'

describe('breakerChip', () => {
  it('counts down in backoff and never goes negative', () => {
    const b = { state: 'backoff' as const, failures: 2, retryAfterS: 30, crashLine: null }
    expect(breakerChip(b)?.label).toBe('retry in 30s')
    expect(breakerChip(b, 10)?.label).toBe('retry in 20s')
    expect(breakerChip(b, 99)?.label).toBe('retry in 0s')
    expect(breakerChip(b)?.tone).toBe('warn')
  })
  it('parks with the failure count and says a manual start loads at once', () => {
    const c = breakerChip({ state: 'parked', failures: 1, retryAfterS: 60, crashLine: 'unknown model architecture' })
    expect(c?.label).toBe('parked · 1 failure')
    expect(c?.tone).toBe('err')
    expect(c?.tooltip).toContain('a manual Start/Restart attempts a load immediately')
    expect(c?.tooltip).toContain('Last crash: unknown model architecture')
  })
  it('shows a pending trial and nothing when the breaker is closed', () => {
    expect(breakerChip({ state: 'half-open', failures: 3, retryAfterS: 0, crashLine: null })?.label).toBe('trial pending')
    expect(breakerChip(null)).toBeNull()
  })
  it('reads the breaker from the real slot payload and puts it in the failed tooltip', () => {
    const [row] = slotRows([{ name: 'a', type: 'llm', status: 'error', error: 'boom', metadata: { breaker: { state: 'parked', failures: 4, retry_after_s: 12 }, last_crash_line: 'oom' } }])
    expect(row.breaker).toEqual({ state: 'parked', failures: 4, retryAfterS: 12, crashLine: 'oom' })
    expect(stateTip(row)).toContain('parked after 4 failures')
    const [plain] = slotRows([{ name: 'b', type: 'llm', status: 'loaded' }])
    expect(plain.breaker).toBeNull()
  })
})
