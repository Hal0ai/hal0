import { describe, expect, it } from 'vitest'
import { arrayHolders, arrayOwners, arrayShared, columnsSub, npuHolders, npuStatusParts, npuTabVisible, NPU_TABS, validNpuTab, type NpuOccupancy } from '../npu'

const occ = (o: Partial<NpuOccupancy> = {}): NpuOccupancy => ({ present: true, slots: [], ...o })

describe('npu helpers', () => {
  it('shows the tab when the NPU is present or a slot lives on it', () => {
    expect(npuTabVisible(occ(), [])).toBe(true)
    expect(npuTabVisible(occ({ present: false }), [{ device: 'npu' }])).toBe(true)
    expect(npuTabVisible(occ({ present: false }), [{ device: 'gpu' }])).toBe(false)
    expect(npuTabVisible(undefined, [])).toBe(false)
  })
  it('knows the three tab ids', () => {
    expect(NPU_TABS.map((t) => t.id)).toEqual(['lanes', 'models', 'engines'])
    expect(validNpuTab('x')).toBeNull()
  })
  it('does not count shadow rows or offline rows as holders', () => {
    expect(npuHolders([{ state: 'serving' }, { state: 'offline' }, { state: 'serving', served_by: 'a' }])).toHaveLength(1)
  })
  it('paints columns by owner and flags a shared array', () => {
    const hs = arrayHolders([{ name: 'a', cols: [0, 1, 2, 3], engine: 'flm', state: 'serving' }, { name: 'b', cols: [4, 99], engine: 'xdna' }, { name: 'c', served_by: 'a', cols: [0] }])
    expect(hs.map((h) => h.name)).toEqual(['a', 'b'])
    expect(hs[1].cols).toEqual([4])
    expect(arrayOwners(hs).map((o) => o?.name ?? null)).toEqual(['a', 'a', 'a', 'a', 'b', null, null, null])
    expect(arrayShared(hs)).toBe(true)
  })
  it('builds the status line, warning on a non-turbo power mode with an xdna lane up', () => {
    const parts = npuStatusParts(occ({ slots: [{ name: 'g', engine: 'xdna', state: 'ready' }], npu_host: { device_node: '/dev/accel/accel0', driver_loaded: true } }), { npu_pmode: 'default', npu_fclk: 1000 })
    const by = (k: string) => parts.find((p) => p.k === k)!
    expect(by('pmode').tone).toBe('warn')
    expect(by('fclk').v).toBe('1000 MHz')
    expect(by('device').v).toBe('/dev/accel/accel0 · driver loaded')
    expect(by('flm').v).toBe('—')
  })
  it('says columns are not reported when the probe fails', () => {
    expect(columnsSub(occ({ columns_available: false }))).toBe('columns not reported')
    expect(columnsSub(occ({ cols_total: 8, cols_used: 4, columns_source: 'host' }))).toBe('4/8 columns · shared')
  })
})
