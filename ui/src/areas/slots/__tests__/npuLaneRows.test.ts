import { describe, expect, it } from 'vitest'
import { activityLevel, ageLabel, dutyCells, fmtMs, fmtRate, niceMax, npuLaneRows, stackSeries } from '../npuActivity'

const occ = [
  { name: 'flm', engine: 'flm', state: 'ready', cols: [0, 1, 2, 3, 4, 5, 6, 7], model: 'gemma4-it:e4b', gb: 4, last_used_age_s: 3 },
  { name: 'flm-stt', engine: 'flm', state: 'ready', cols: [0, 1, 2, 3, 4, 5, 6, 7], model: 'whisper-v3:turbo', gb: null, served_by: 'flm', last_used_age_s: 250 },
  { name: 'flm-embed', engine: 'flm', state: 'off', cols: [], model: 'embedding-gemma', gb: null, served_by: 'flm' },
  { name: 'npu-fast', engine: 'xdna', state: 'idle', cols: [0, 1, 2, 3, 4, 5, 6, 7], model: 'qwen3.5-0.8b', gb: null, last_used_age_s: null },
  { name: 'npu-lfm', engine: 'xdna', state: 'offline', cols: [], model: 'lfm2', gb: null },
] as never

describe('npuLaneRows', () => {
  it('lists the lanes that are up, the anchor STT row included, offline/off ones dropped', () => {
    const rows = npuLaneRows(occ, [], undefined, true)
    expect(rows.map((r) => r.name)).toEqual(['flm', 'flm-stt', 'npu-fast'])
  })
  it('roles, columns and the shared marker', () => {
    const [flm, stt, ggml] = npuLaneRows(occ, [], undefined, true)
    expect([flm.role, flm.cols, flm.engine]).toEqual(['chat', '8 · shared', 'flm'])
    expect([stt.role, stt.cols]).toEqual(['stt', 'shares flm'])
    expect([ggml.role, ggml.engine]).toEqual(['chat', 'xdna'])
    expect(npuLaneRows(occ, [], undefined, false)[0].cols).toBe('8')
  })
  it('live tok/s from the slot metrics while serving, null when idle; activity by name', () => {
    const lane = { tps: [1], peak_tps: 1, tokens: 1, requests: 2, errors: 0, ttft_p50_ms: 300 }
    const serving = (occ as unknown as Array<Record<string, unknown>>).map((o) => (o.name === 'flm' ? { ...o, state: 'serving' } : o)) as never
    const rows = npuLaneRows(
      serving,
      [{ name: 'flm', toks: 18.2 }, { name: 'npu-fast', toks: 0 }],
      { flm: lane },
      false,
    )
    expect(rows[0].nowToks).toBe(18.2)
    expect(rows[0].activity).toBe(lane)
    expect(rows[2].nowToks).toBeNull()
    expect(rows[2].activity).toBeNull()
    expect(rows[1].lastUsedAge).toBe(250)
  })
  it('a lane back at ready drops its last sample instead of showing it as live', () => {
    // The backend keeps a slot's last tok/s after the request ends.
    const rows = npuLaneRows(occ, [{ name: 'flm', toks: 18.2 }], undefined, false)
    expect(rows[0].nowToks).toBeNull()
  })
})

describe('chart maths', () => {
  it('niceMax pads the peak and rounds to a step', () => {
    expect(niceMax(0)).toBe(10)
    expect(niceMax(4)).toBe(5)
    expect(niceMax(18)).toBe(30)
  })
  it('stacks series bottom-up in one box', () => {
    const { paths, yMax } = stackSeries([{ key: 'a', values: [1, 2] }, { key: 'b', values: [1, 1] }], 96)
    expect(paths.map((p) => p.key)).toEqual(['a', 'b'])
    expect(yMax).toBe(5)
    expect(paths[0].line.startsWith('M0.0,')).toBe(true)
    expect(paths[1].area.endsWith('Z')).toBe(true)
  })
  it('an empty series list has no paths', () => {
    expect(stackSeries([], 96).paths).toEqual([])
  })
  it('formats ages, rates, latency and the duty strip', () => {
    expect([ageLabel(null), ageLabel(2), ageLabel(30), ageLabel(250), ageLabel(7300)]).toEqual(['–', 'now', '30s', '4m', '2h'])
    expect([fmtRate(8), fmtRate(null)]).toEqual(['8.0', '–'])
    expect([fmtMs(410), fmtMs(2400), fmtMs(null)]).toEqual(['410 ms', '2.4 s', '–'])
    expect(dutyCells([null, null])).toBeNull()
    expect(dutyCells([0, 1, null])?.map((c) => c.opacity)).toEqual([0.1, 1, 0])
  })
  it('the array level blends duty and throughput, clamped', () => {
    expect(activityLevel(null, 0)).toBe(0)
    expect(activityLevel(100, 1000)).toBe(1)
    expect(activityLevel(50, 0)).toBeCloseTo(0.25)
  })
})
