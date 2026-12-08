import { describe, expect, it, test } from 'vitest'
import { hardwareRows } from '../rows'

// The route returns utilisation as a 0..1 fraction; the old code printed it unscaled ("1 %").
describe('hardwareRows load figures', () => {
  it('scales GPU, CPU and NPU fractions to percent', () => {
    const rows = hardwareRows({
      stats: { gpu_util: 0.85, cpu_util: 0.111, npu_util: 0.5 } as never,
      power: null,
      hardware: undefined,
    })
    const by = Object.fromEntries(rows.map((r) => [r.key, r.value]))
    expect(by.gpu).toBe('85 %')
    expect(by.cpu).toBe('11 %')
    expect(by.npu).toBe('50 %')
  })
})

describe('pinned gpu and the disk share', () => {
  test('test_forced_high_gpu_reads_pinned_with_no_line', () => {
    const rows = hardwareRows({
      stats: { gpu_util: 1, util_is_forced_high: true } as never,
      power: null,
      hardware: undefined,
      fleet: { gpu_util: [1, 1], npu_util: [] },
    })
    expect(rows[0].value).toBe('pinned')
    expect(rows[0].points).toEqual([])
  })
  test('test_disk_shows_percent_free_and_warns_at_ten_percent', () => {
    const at = (free: number) =>
      hardwareRows({ stats: undefined, power: null, hardware: { diskFreeMb: free, diskTotalMb: 1000 } as never }).find((r) => r.key === 'disk')
    expect(at(340)?.sub).toBe('34% free')
    expect(at(340)?.tone).toBe('ok')
    expect(at(90)?.tone).toBe('warn')
  })
})
