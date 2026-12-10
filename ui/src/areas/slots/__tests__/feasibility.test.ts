import { describe, expect, it } from 'vitest'
import { feasibilityHint, fitSentence } from '../feasibility'

const GB = 1024 ** 3

const row = (verdict: string) => ({ verdict, needed_mb: 20480, gtt_free_mb: 10240, gtt_total_mb: 98304 })

describe('feasibilityHint', () => {
  it('says fits with the numbers', () => {
    expect(feasibilityHint(row('fits'))).toEqual({ tone: 'ok', text: '✓ model + ceiling ≈ 20 GB · 10 GB GTT free — fits' })
  })
  it('says tight with the advice', () => {
    expect(feasibilityHint(row('tight')).text).toBe('◐ ≈ 20 GB needed · 10 GB GTT free — tight. May load with swap pressure; lower the ceiling or free another slot.')
  })
  it('says exceeds, and that it saves anyway', () => {
    const h = feasibilityHint(row('exceeds'))
    expect(h.tone).toBe('err')
    expect(h.text).toBe('○ ≈ 20 GB needed · exceeds 10 GB free — will likely fail to load. Saves anyway; the slot will report the failure.')
  })
  it('names the total when the model exceeds the whole pool', () => {
    expect(feasibilityHint(row('exceeds_total')).text).toContain('exceeds 96 GB total GTT')
  })
  it('says nothing for unknown or a slot already loaded', () => {
    expect(feasibilityHint(row('unknown'))).toEqual({ tone: null, text: '' })
    expect(feasibilityHint(row('loaded'))).toEqual({ tone: null, text: '' })
  })
})

describe('fitSentence (a size and the free memory, no probe)', () => {
  it('says fits with the numbers', () => {
    expect(fitSentence(4 * GB, 32 * GB)).toEqual({ tone: 'ok', text: '✓ model + ceiling ≈ 4 GB · 32 GB GTT free — fits' })
  })
  it('says tight within 10% of free', () => {
    const h = fitSentence(30 * GB, 32 * GB)
    expect(h.tone).toBe('warn')
    expect(h.text).toBe('◐ ≈ 30 GB needed · 32 GB GTT free — tight. May load with swap pressure; lower the ceiling or free another slot.')
  })
  it('says exceeds over the free memory, and that it saves anyway', () => {
    const h = fitSentence(40 * GB, 32 * GB)
    expect(h.tone).toBe('err')
    expect(h.text).toBe('○ ≈ 40 GB needed · exceeds 32 GB free — will likely fail to load. Saves anyway; the slot will report the failure.')
  })
  it('names the total when the pool is known and too small', () => {
    expect(fitSentence(40 * GB, 8 * GB, 32 * GB).text).toContain('exceeds 32 GB total GTT')
  })
  it('says nothing without a size or a free figure', () => {
    expect(fitSentence(null, 32 * GB).tone).toBeNull()
    expect(fitSentence(4 * GB, 0).tone).toBeNull()
  })
})
