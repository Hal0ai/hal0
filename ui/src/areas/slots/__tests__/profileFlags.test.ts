import { describe, expect, it } from 'vitest'
import { flagsError } from '../profileFlags'

describe('flag refusals on the profile form', () => {
  it('lets ordinary tuning through', () => {
    expect(flagsError('-fa on -b 2048', null)).toBeNull()
    expect(flagsError('', null)).toBeNull()
  })
  it('says a hardware flag belongs on the slot', () => {
    expect(flagsError('-ngl 99', null)).toMatch(/is hardware .* belongs on the slot/)
  })
  it('says hal0 computes a managed flag', () => {
    expect(flagsError('--port 8080', null)).toMatch(/is computed by hal0/)
  })
  it('says a model-fact flag is not for a profile', () => {
    expect(flagsError('--jinja', null)).toMatch(/can't be set on a profile .* model/)
  })
  it('says a host-owned flag is managed by hal0', () => {
    expect(flagsError('--api-key abc', null)).toMatch(/hal0 manages all of that/)
  })
  it('names a value with no flag in front of it', () => {
    expect(flagsError('-fa on stray', null)).toMatch(/has no flag in front of it/)
  })
  it('reads a halogen engine as HALOGEN_NAME=value tokens', () => {
    expect(flagsError('-fa on', { knobs: [], denied: [] })).toMatch(/not a HALOGEN_NAME=value setting/)
    expect(flagsError('HALOGEN_X=', { knobs: [], denied: [] })).toMatch(/needs a value/)
  })
})
