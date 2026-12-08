import { describe, expect, it } from 'vitest'
import { hardwareRows } from '../rows'

// The route returns utilisation as a 0..1 fraction; the old code printed it unscaled ("1 %").
describe('hardwareRows load figures', () => {
  it('scales GPU, CPU and NPU fractions to percent', () => {
    const rows = hardwareRows({
      stats: { gpu_util: 0.85, cpu_util: 0.111, npu_util: 0.5 } as never,
      power: null,
      throughput: null,
      hardware: undefined,
    })
    const by = Object.fromEntries(rows.map((r) => [r.key, r.value]))
    expect(by.gpu).toBe('85 %')
    expect(by.cpu).toBe('11 %')
    expect(by.npu).toBe('50 %')
  })
})
