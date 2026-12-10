// @vitest-environment happy-dom
// The NPU Models and Engines & profiles panels, ported from the 1.9 npu-models-panel and
// npu-engines-panel tests onto the 2.0 shell.
import { act } from 'react'
import { afterEach, beforeEach, describe, expect, test, vi } from 'vitest'
import { mount, type Mounted } from '../../../test/mount'
import { NpuModelsPanel } from '../NpuModelsPanel'
import { NpuEnginesPanel } from '../NpuEnginesPanel'
import { NpuTab } from '../NpuTab'
import { profileRows } from '../rows'

const fit = {
  models: {
    'qwen3-4b': { xdna_path: 'fused', reason: 'all ops fit' },
    'qwen35-0.8b': { xdna_path: 'per-op', reason: 'blk.0.ssm_out.weight is Q4_K, not Q5_K' },
    'gemma4-e4b': { xdna_path: 'per-op', reason: "architecture 'gemma4' is not 'qwen35'" },
  },
}
const models = {
  models: [
    { id: 'qwen3-4b', type: 'llm', size_bytes: 2.5 * 1024 ** 3, architecture: 'granite' },
    { id: 'qwen35-0.8b', type: 'llm', size_bytes: 0.6 * 1024 ** 3 },
    { id: 'gemma4-e4b', type: 'llm', size_bytes: 6.9 * 1024 ** 3, architecture: 'gemma4' },
  ],
}
const slots = [
  { name: 'flm', binary: '', type: 'llm' },
  { name: 'npu-gguf', binary: 'xdna', model: 'qwen3-4b' },
  { name: 'gg1', profile: 'xdna', binary: 'xdna' },
  { name: 'flm1', profile: 'flm', type: 'llm' },
]
const profiles = [
  { name: 'flm', runner: 'flm', seed: true, ctx_size: 16384, flags: '' },
  { name: 'xdna', runner: 'xdna', seed: true, ctx_size: 8192, vision: 'off', flags: '' },
  { name: 'chat', runner: 'llama', seed: true, flags: '-fa on' },
]

let m: Mounted | null = null
const t = (id: string): HTMLElement | null => m?.container.querySelector(`[data-testid="${id}"]`) ?? null
const click = async (el: HTMLElement | null) => {
  if (!el) throw new Error('missing element')
  await act(async () => { el.click() })
}

beforeEach(() => {
  vi.stubGlobal('fetch', vi.fn(async () => new Response('{}', { status: 200, headers: { 'content-type': 'application/json' } })))
})
afterEach(() => {
  m?.unmount()
  m = null
  vi.unstubAllGlobals()
})

describe('NpuModelsPanel', () => {
  const seed: [string[], unknown][] = [[['xdna-fit'], fit.models], [['models'], models], [['slots'], slots]]
  const open = (onOpenSlot = vi.fn()) => {
    m = mount(<NpuModelsPanel xdnaSlots={new Set(['gg1'])} onOpenSlot={onOpenSlot} />, { queryData: seed })
    return onOpenSlot
  }

  test('lists the GGUF rows with architecture, size, fit and the slots that use them', () => {
    open()
    expect(t('gguf-arch-qwen3-4b')?.textContent).toBe('granite')
    expect(t('gguf-arch-qwen35-0.8b')?.textContent).toBe('–')
    expect(t('gguf-qwen3-4b-fit')?.textContent).toBe('✓ fused')
    expect(t('gguf-qwen3-4b-why')).toBeNull()
    expect(t('gguf-row-qwen3-4b')?.textContent).toContain('2.5 GB')
    expect(t('gguf-used-qwen3-4b-npu-gguf')).not.toBeNull()
  })

  test('a per-op row names its blocker in one chip; only a requantize-fixable row gets "copy fix"', () => {
    open()
    expect(t('gguf-qwen35-0.8b-fit')?.textContent).toBe('per-op')
    expect(t('gguf-qwen35-0.8b-why')?.textContent).toBe('ssm_out q4_k')
    expect(t('gguf-gemma4-e4b-why')?.textContent).toBe('gemma4 arch')
    expect(t('gguf-gemma4-e4b-fix')).toBeNull()
    expect(t('gguf-qwen35-0.8b-fix')).not.toBeNull()
    expect(m?.text()).not.toContain('is not')
  })

  test('the copy fix button copies the requantize command', async () => {
    open()
    const copied: string[] = []
    Object.defineProperty(navigator, 'clipboard', { configurable: true, value: { writeText: (s: string) => { copied.push(s); return Promise.resolve() } } })
    await click(t('gguf-qwen35-0.8b-fix'))
    expect(copied[0]).toContain('llama-quantize --tensor-type ssm_out=q5_K')
  })

  test('a used-by slot opens its drawer in the page', async () => {
    const onOpen = open()
    await click(t('gguf-used-qwen3-4b-npu-gguf'))
    expect(onOpen).toHaveBeenCalledWith('npu-gguf')
  })

  test('says so when no chat model can run on the NPU', () => {
    m = mount(<NpuModelsPanel xdnaSlots={new Set()} onOpenSlot={vi.fn()} />, { queryData: [[['xdna-fit'], {}], [['models'], models], [['slots'], slots]] })
    expect(m.text()).toContain('No chat models on this box can run on the NPU.')
  })

  test('says so when the fit cannot be read', async () => {
    vi.stubGlobal('fetch', vi.fn(async () => new Response('{"error":{"message":"x"}}', { status: 500, headers: { 'content-type': 'application/json' } })))
    m = mount(<NpuModelsPanel xdnaSlots={new Set()} onOpenSlot={vi.fn()} />)
    expect(m.text()).toContain('Reading the NPU.')
    await act(async () => { await new Promise((r) => setTimeout(r, 20)) })
    expect(m.text()).toContain('The NPU fit of the models could not be read.')
  })
})

describe('NpuEnginesPanel', () => {
  const rows = profileRows(profiles, [])
  const render = (occ: unknown, hw: unknown, extra: Partial<Parameters<typeof NpuEnginesPanel>[0]> = {}) => {
    const onOpenSlot = vi.fn()
    const onProfileAction = vi.fn()
    m = mount(<NpuEnginesPanel occ={occ as never} hw={hw as never} profiles={rows} runtimes={[]} onProfileAction={onProfileAction} onOpenSlot={onOpenSlot} {...extra} />, { queryData: [[['profiles'], profiles], [['slots'], slots]] })
    return { onOpenSlot, onProfileAction }
  }

  test('null facts render unknown and a dash, never ok', () => {
    render({ npu_host: null, npu_engines: null }, {})
    expect(t('ready-pmode')?.dataset.state).toBe('unknown')
    expect(t('engine-flm-image')?.textContent).toBe('–')
    expect(t('engine-xdna-pulled')?.textContent).toBe('unknown')
  })

  test('a default power mode shows the turbo command with a copy button', async () => {
    render({ npu_host: null }, { npu_pmode: 'default' })
    expect(t('ready-pmode')?.textContent).toContain('sudo xrt-smi configure --pmode turbo')
    const copied: string[] = []
    Object.defineProperty(navigator, 'clipboard', { configurable: true, value: { writeText: (s: string) => { copied.push(s); return Promise.resolve() } } })
    await click(t('ready-pmode-copy'))
    expect(copied[0]).toBe('sudo xrt-smi configure --pmode turbo')
  })

  test('engines show their image facts and the locked setting', () => {
    render({ npu_engines: { flm: { image: 'flm:1', version: '0.9' }, xdna: { image: 'x:2', tag: 'v2', pulled: true } } }, {})
    expect(t('engine-flm-version')?.textContent).toBe('0.9')
    expect(t('engine-xdna-pulled')?.textContent).toBe('yes')
    expect(t('engine-xdna-locked')?.textContent).toBe('GGML_XDNA_PGEMM_GLU_A=0')
  })

  test('profiles list the NPU ones only, with used-by slots that open their drawer', async () => {
    const { onOpenSlot } = render({}, {})
    expect(t('npu-profile-chat')).toBeNull()
    expect(t('npu-profile-xdna')).not.toBeNull()
    await click(t('npu-used-gg1'))
    expect(onOpenSlot).toHaveBeenCalledWith('gg1')
    await click(t('npu-used-flm1'))
    expect(onOpenSlot).toHaveBeenCalledWith('flm1')
  })

  test('Duplicate opens the profile form for a copy of the profile', async () => {
    render({}, {})
    const btn = [...(t('npu-profile-xdna')?.querySelectorAll('button') ?? [])].find((b) => b.textContent?.includes('Duplicate'))
    await click(btn ?? null)
    expect((document.body.querySelector('input') as HTMLInputElement).value).toBe('xdna-copy')
  })

  test('refresh reads the FLM catalogue again', async () => {
    render({}, {})
    const btn = [...(m?.container.querySelectorAll('button') ?? [])].find((b) => b.textContent?.includes('Refresh catalogue'))
    await click(btn ?? null)
    const calls = (fetch as unknown as { mock: { calls: unknown[][] } }).mock.calls.map((c) => String(c[0]))
    expect(calls.some((u) => u.includes('/api/slots/flm/models'))).toBe(true)
  })
})

describe('NpuTab sub-tabs', () => {
  const occ = { present: true, slots: [{ name: 'gg1', engine: 'xdna', state: 'serving', cols: [0, 1] }], npu_host: null, npu_engines: null }
  const seed: [string[], unknown][] = [[['npu-occupancy'], occ], [['npu-hardware'], {}], [['xdna-fit'], fit.models], [['models'], models], [['slots'], slots], [['profiles'], profiles]]
  test('Models and Engines render their panels instead of a placeholder', () => {
    m = mount(<NpuTab sub="models" />, { queryData: seed })
    expect(t('npu-models')).not.toBeNull()
    expect(m.text()).not.toContain('not in this build')
    m.unmount()
    m = mount(<NpuTab sub="engines" />, { queryData: seed })
    expect(t('npu-engines')).not.toBeNull()
    expect(t('npu-profile-flm')).not.toBeNull()
  })
})
