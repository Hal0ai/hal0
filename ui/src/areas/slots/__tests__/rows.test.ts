import { describe, expect, test } from 'vitest'
import type { Agent } from '../../../api/v2/types'
import { boxMemory } from '../../../api/v2/boxMemory'
import { attachSlots, fits, memoryParts, modelMark, modelRows, SLOT_TYPE, slotGroups, slotRows, stateTone, slotModelLabel } from '../rows'

const agent = (name: string, slots: string[]): Agent => ({
  name,
  kind: 'hermes-profile',
  created_at: '2026-12-08T09:00:00Z',
  grants: { slots, default_slot: slots[0] ?? '', shared: 'read', private_read: true, private_write: false, tools: [], may_run: [] },
})

const wireSlot = (over: Record<string, unknown> = {}) => ({
  name: 'agent',
  status: 'serving',
  model: 'qwen3-8b-q4',
  type: 'llm',
  group: 'chat',
  backend: 'vulkan',
  device: 'gpu-vulkan',
  provider: 'llama-server',
  profile: 'agent',
  mem_mb: 1024,
  metrics: { tokens_per_sec: 42.5, ctx: 32768 },
  ...over,
})

describe('slot row adapters', () => {
  test('test_utility_jobs_group_as_utility', () => {
    const rows = slotRows([
      wireSlot({ name: 'agent' }),
      wireSlot({ name: 'stt', type: 'transcription', group: 'speech' }),
      wireSlot({ name: 'embed', type: 'embedding', group: 'apps' }),
      wireSlot({ name: 'tts', type: 'tts', group: 'speech' }),
      wireSlot({ name: 'rerank', type: 'reranking', group: 'apps' }),
      wireSlot({ name: 'img', type: 'image', group: 'image' }),
    ])
    const groups = slotGroups(rows)
    expect(groups.map((g) => g.key)).toEqual(['model', 'utility'])
    expect(groups[0].rows.map((r) => r.name)).toEqual(['agent', 'img'])
    expect(groups[1].rows.map((r) => r.name)).toEqual(['stt', 'embed', 'tts', 'rerank'])
    expect(groups[1].rows.every((r) => r.kind === 'utility')).toBe(true)
  })

  test('test_callers_come_from_agent_grants', () => {
    const rows = slotRows([wireSlot({ name: 'agent' })], [agent('hal0', ['agent', 'code']), agent('builder', ['code'])])
    expect(rows[0].callers).toEqual(['hal0'])
    const other = slotRows([wireSlot({ name: 'scratch' })], [agent('hal0', ['agent'])])
    expect(other[0].callers).toEqual([])
  })

  test('test_backend_uses_engine_dot_device', () => {
    const rows = slotRows([wireSlot({ backend: 'vulkan', device: 'gpu-vulkan', provider: 'llama-server' })])
    expect(rows[0].backend).toBe('llama.cpp · Vulkan')
    const flm = slotRows([wireSlot({ backend: 'npu', device: 'npu', provider: 'flm' })])
    expect(flm[0].backend).toBe('FastFlowLM · NPU')
  })

  test('test_vision_from_model_flag_not_slot_kind', () => {
    const models = modelRows([{ id: 'm1', name: 'm1', capabilities: ['chat', 'vision'], size_bytes: 10 }])
    const rows = slotRows([wireSlot({ model: 'm1' })], [], models)
    expect(rows[0].vision).toBe(true)
    const plain = modelRows([{ id: 'm2', name: 'm2', capabilities: ['chat'], size_bytes: 10 }])
    const imgSlot = slotRows([wireSlot({ model: 'm2', type: 'image', group: 'image' })], [], plain)
    expect(imgSlot[0].vision).toBe(false)
    expect(imgSlot[0].kind).toBe('model')
  })

  test('test_fits_counts_the_replaced_model_as_freed', () => {
    const rows = slotRows([wireSlot({ name: 'agent', mem_mb: 1024 })])
    const replacing = rows[0]
    const tight = fits({ bytes: 2 * 1024 * 1024 * 1024 }, 1024 * 1024 * 1024, replacing)
    expect(tight.ok).toBe(true)
    const without = fits({ bytes: 2 * 1024 * 1024 * 1024 }, 1024 * 1024 * 1024, null)
    expect(without.ok).toBe(false)
    expect(without.shortBytes).toBe(1024 * 1024 * 1024)
  })

  test('test_missing_optional_fields_become_null_not_nan', () => {
    const rows = slotRows([{ name: 'scratch', status: 'offline' }])
    const row = rows[0]
    expect(row.ctx).toBeNull()
    expect(row.memBytes).toBeNull()
    expect(row.tokensPerS).toBeNull()
    expect(row.model).toBeNull()
    expect(row.reason).toBeNull()
    expect(row.profile).toBeNull()
    expect(Number.isNaN(row.ctx as unknown as number)).toBe(false)
    expect(row.state).toBe('unloaded')
    expect(stateTone(row.state)).toBe('idle')
  })

  test('test_memory_parts_sum_never_exceeds_total', () => {
    const rows = slotRows([wireSlot({ name: 'a', mem_mb: 512 }), wireSlot({ name: 'b', mem_mb: 512 })])
    const parts = memoryParts(rows, 2 * 1024 * 1024 * 1024)
    const sum = parts.reduce((n, p) => n + p.value, 0)
    expect(sum).toBeLessThanOrEqual(2 * 1024 * 1024 * 1024)
    const over = memoryParts(rows, 1024 * 1024)
    expect(over.reduce((n, p) => n + p.value, 0)).toBeLessThanOrEqual(1024 * 1024)
  })
})

describe('what the Slots list counts and sends', () => {
  test('test_synthetic_upstream_rows_and_memory_slot_are_not_listed', () => {
    const rows = slotRows([
      wireSlot({ name: 'agent' }),
      wireSlot({ name: 'hermes', kind: 'remote', _synthetic: true }),
      wireSlot({ name: 'hal0', kind: 'slot', _synthetic: true }),
      wireSlot({ name: 'memory' }),
    ])
    expect(rows.map((r) => r.name)).toEqual(['agent'])
  })
  test('test_create_sends_the_backends_slot_type_names', () => {
    expect(SLOT_TYPE).toEqual({ text: 'llm', image: 'image', stt: 'transcription', tts: 'tts', embed: 'embedding', rerank: 'reranking' })
  })
})

describe('one memory budget', () => {
  const budget = {
    gpu: { total_gb: 84, used_gb: 8.1, free_gb: 75.9, other_guests_gb: 5.3, this_box: [{ slot: 'agent', gb: 2.8 }], image_engine_slot: null, image_engine_gb: 0 },
    ram: { limit_gb: 16, used_gb: 6.1, free_gb: 9.9 },
  } as never
  test('test_memory_total_is_the_gpu_pool_never_gpu_plus_ram', () => {
    const m = boxMemory(budget)
    expect(m).toMatchObject({ pool: 'gpu', totalGb: 84, freeGb: 75.9, otherGb: 5.3 })
    expect(m?.slotGb).toEqual({ agent: 2.8 })
  })
  test('test_memory_falls_back_to_ram_without_a_gpu_pool', () => {
    expect(boxMemory({ ram: { limit_gb: 16, used_gb: 6.1, free_gb: 9.9 } } as never)).toMatchObject({ pool: 'ram', totalGb: 16, freeGb: 9.9 })
  })
})

describe('real box shape: the slot reports the alias `model`', () => {
  const realModels = [
    { id: 'model', name: 'model', path: '/var/lib/hal0/models/chat/lfm2.5-2.6b/model.gguf', size_bytes: 2874779648, capabilities: ['chat'], origin: 'local', metadata: { discovered: true } },
  ]
  const realSlots = [{ name: 'agent', type: 'llm', state: 'idle', model_id: 'model', models: ['model'], backend: 'vulkan', provider: 'llama-server' }]

  test('test_model_in_a_slot_is_marked_and_names_the_slot_on_real_data', () => {
    const registry = modelRows(realModels)
    const slots = slotRows(realSlots, [], registry)
    const [m] = attachSlots(registry, slots)
    expect(m.slots).toEqual(['agent'])
    expect(m.loaded).toEqual(['agent'])
    expect(modelMark(m, 0).tone).toBe('ok')
  })

  test('test_the_memory_slot_binds_its_model_but_is_not_a_row', () => {
    const registry = modelRows(realModels)
    const wire = [wireSlot({ name: 'agent', model: 'qwen3-8b-q4' }), wireSlot({ name: 'memory', model: 'qwen3-8b-q4', group: 'utility' })]
    expect(slotRows(wire, [], registry).map((r) => r.name)).toEqual(['agent'])
    const holders = slotRows(wire, [], registry, true)
    expect(holders.map((r) => r.name).sort()).toEqual(['agent', 'memory'])
  })

  test('test_alias_model_shows_the_folder_name_not_the_alias', () => {
    const registry = modelRows(realModels)
    expect(registry[0].name).toBe('lfm2.5-2.6b')
    expect(slotRows(realSlots, [], registry)[0].modelName).toBe('lfm2.5-2.6b')
  })
})

describe('slotModelLabel (#4572)', () => {
  const registry = modelRows([{ id: 'model', name: 'model', path: '/var/lib/hal0/models/chat/lfm2.5-2.6b/model.gguf', origin: 'local' }])
  test('test_the_alias_resolves_to_the_registry_name', () => {
    expect(slotModelLabel({ name: 'agent', model_id: 'model', models: ['model'] }, registry)).toBe('lfm2.5-2.6b')
  })
  test('test_an_unknown_model_keeps_its_id_and_none_is_empty', () => {
    expect(slotModelLabel({ name: 'a', model_id: 'qwen3-8b' }, registry)).toBe('qwen3-8b')
    expect(slotModelLabel({ name: 'a' }, registry)).toBe('')
  })
})
