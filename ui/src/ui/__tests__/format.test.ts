import { describe, expect, test } from 'vitest'
import { backendLabel, bytes, count, duration, relTime } from '../format'

describe('format', () => {
  test('test_backend_label_is_engine_dot_device', () => {
    expect(backendLabel('llama-server', 'vulkan')).toBe('llama.cpp · Vulkan')
    expect(backendLabel('flm', 'npu')).toBe('FastFlowLM · NPU')
  })
  test('test_backend_label_never_contains_colon_or_runner', () => {
    for (const e of ['llama-server', 'flm', 'halogen', 'kokoro', 'moonshine', 'comfyui', 'qwen3tts']) {
      for (const d of ['vulkan', 'rocm', 'cuda', 'cpu', 'xdna', 'standard']) {
        const l = backendLabel(e, d)
        expect(l).not.toMatch(/:|runner|recipe/i)
      }
    }
  })
  test('test_unknown_engine_falls_back_to_raw_names_with_dot', () => {
    expect(backendLabel('mystery', 'quantum')).toBe('mystery · quantum')
  })
  test('test_duration_and_reltime_never_return_nan', () => {
    const now = new Date('2026-12-08T12:00:00Z')
    for (const v of [NaN, -5, Infinity, undefined as unknown as number]) {
      expect(duration(v)).not.toMatch(/NaN|undefined/)
      expect(bytes(v)).not.toMatch(/NaN|undefined/)
      expect(count(v)).not.toMatch(/NaN|undefined/)
    }
    for (const v of ['', 'nope', undefined as unknown as string]) expect(relTime(v, now)).not.toMatch(/NaN|undefined/)
    expect(duration(95)).toBe('1m 35s')
    expect(relTime('2026-12-08T11:57:00Z', now)).toBe('3m ago')
  })
})
