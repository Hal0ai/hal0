import { describe, expect, test } from 'vitest'
import { commitOutcome, defaultProjector, diskShort, fitOf, modelIdOf, quantOf, readCommit, readPull, readRepo, readScan, readSuggestion, repoFrom, repoOk } from '../addModel'

const GB = 1024 ** 3

describe('add a model: logic', () => {
  test('the id is the slug of the file stem', () => {
    expect(modelIdOf('Qwen3-8B-Q4_K_M.gguf')).toBe('qwen3-8b-q4-k-m')
    expect(modelIdOf('dir/My Model (v2).gguf')).toBe('my-model-v2')
    expect(modelIdOf('....gguf')).toBe('model')
  })

  test('quantisation is read from the file name', () => {
    expect(quantOf('x-Q4_K_M.gguf')).toBe('Q4_K_M')
    expect(quantOf('mmproj-F16.gguf')).toBe('F16')
    expect(quantOf('x-IQ4_XS.gguf')).toBe('IQ4_XS')
    expect(quantOf('plain.gguf')).toBeNull()
  })

  test('a repository is owner/name, or an address that points at one', () => {
    expect(repoOk('Qwen/Qwen3-8B-GGUF')).toBe(true)
    expect(repoOk('qwen')).toBe(false)
    expect(repoFrom('https://huggingface.co/Qwen/Qwen3-8B-GGUF/tree/main')).toBe('Qwen/Qwen3-8B-GGUF')
    expect(repoFrom(' qwen ')).toBe('qwen')
  })

  test('the projector order is F16, BF16, own quantisation, smallest', () => {
    const p = (id: string, quant: string, bytes: number) => ({ id, quant, bytes })
    expect(defaultProjector([p('a', 'F32', 4), p('b', 'F16', 2), p('c', 'BF16', 2)], 'Q4_K_M')?.id).toBe('b')
    expect(defaultProjector([p('a', 'F32', 4), p('c', 'BF16', 2)], 'Q4_K_M')?.id).toBe('c')
    expect(defaultProjector([p('a', 'F32', 4), p('d', 'Q4_K_M', 1), p('e', 'Q8_0', 3)], 'Q4_K_M')?.id).toBe('d')
    expect(defaultProjector([p('a', 'F32', 4), p('e', 'Q8_0', 3)], 'Q4_K_M')?.id).toBe('e')
    expect(defaultProjector([], 'Q4_K_M')).toBeNull()
  })

  test('fit marks use the free memory with a 10% margin', () => {
    expect(fitOf(4 * GB, 32 * GB)).toBe('fits')
    expect(fitOf(30 * GB, 32 * GB)).toBe('tight')
    expect(fitOf(40 * GB, 32 * GB)).toBe('no')
    expect(fitOf(4 * GB, 0)).toBe('unknown')
  })

  test('disk is short only when it is known and smaller than the need', () => {
    expect(diskShort(10, 5)).toBe(true)
    expect(diskShort(10, 50)).toBe(false)
    expect(diskShort(10, null)).toBe(false)
  })

  test('a repository answer is read into variants, projectors and drafts', () => {
    const r = readRepo({ variants: [{ id: 'm-Q8_0.gguf', quant: 'Q8_0', size_bytes: 8, complete: false }], mmproj: [{ id: 'mm-F16.gguf', quant: 'F16', size_bytes: 1 }], drafts: [{ id: 'd.gguf', repo: 'o/d', size_bytes: 2, kind_hint: 'draft' }] })
    expect(r.variants[0]).toMatchObject({ quant: 'Q8_0', bytes: 8, complete: false })
    expect(r.projectors[0].quant).toBe('F16')
    expect(r.drafts[0]).toMatchObject({ repo: 'o/d', kind: 'draft' })
    expect(readRepo(null).variants).toEqual([])
  })

  test('the suggestion keeps the backend reason', () => {
    expect(readSuggestion({ quant: 'Q6_K', fits_now: true, reason: 'because' })).toEqual({ quant: 'Q6_K', fitsNow: true, reason: 'because' })
    expect(readSuggestion({}).quant).toBeNull()
  })

  test('a scan lists identified files and sets unidentified ones apart', () => {
    const s = readScan({
      preview: [
        { path: '/m/a-Q4_K_M.gguf', kind: 'gguf', suggested_name: 'a', size_bytes: GB, context_length: 8192, suggested_capabilities: ['chat', 'vision'], raw_hints: { quant: 'Q4_K_M' } },
        { path: '/m/x.bin', kind: 'unknown', size_bytes: 3 },
      ],
      skipped: [{ path: '/m/i.safetensors', reason: 'image_asset' }],
    })
    expect(s.rows.filter((r) => r.identified)).toHaveLength(1)
    expect(s.rows[0]).toMatchObject({ vision: true, quant: 'Q4_K_M', id: 'a-q4-k-m' })
    expect(s.rows[1].identified).toBe(false)
    expect(s.skipped[0].reason).toBe('image_asset')
  })

  test('a commit that refuses some rows is a partial failure', () => {
    expect(commitOutcome(2, readCommit({ added: ['a', 'b'], skipped: [] }))).toBe('all')
    expect(commitOutcome(2, readCommit({ added: ['a'], skipped: [{ path: '/b', reason: 'x' }] }))).toBe('partial')
    expect(commitOutcome(2, readCommit({ added: [], skipped: [{ path: '/b', reason: 'x' }] }))).toBe('none')
  })

  test('a pull reads per-file progress and ends in a known state', () => {
    const p = readPull({ state: 'running', bytes_downloaded: 2 * GB, bytes_total: 4 * GB, files: [{ hf_filename: 'a.gguf', kind: 'model', bytes_done: 2 * GB, bytes_total: 3 * GB }, { hf_filename: 'mm.gguf', kind: 'mmproj', bytes_done: 0, bytes_total: GB }] })
    expect(p?.percent).toBe(50)
    expect(p?.files.map((f) => f.percent)).toEqual([67, 0])
    expect(readPull({ state: 'canceled' })?.state).toBe('cancelled')
    expect(readPull({})).toBeNull()
  })
})
