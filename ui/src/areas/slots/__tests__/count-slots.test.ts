import { describe, expect, test } from 'vitest'
import { countSlots } from '../rows'

describe('countSlots', () => {
  test('test_memory_slot_and_synthetic_rows_are_not_slots', () => {
    const slots = [
      { name: 'agent', state: 'ready' },
      { name: 'code', state: 'unloaded' },
      { name: 'memory', state: 'ready' },
      { name: 'upstream-a', state: 'ready', _synthetic: true },
    ]
    expect(countSlots(slots)).toEqual({ loaded: 1, total: 2 })
  })
  test('test_loaded_is_state_case_insensitive', () => {
    expect(countSlots([{ name: 'a', state: 'Serving' }, { name: 'b', state: 'failed' }])).toEqual({ loaded: 1, total: 2 })
  })
})
