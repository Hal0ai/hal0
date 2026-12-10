// @vitest-environment happy-dom
import { act } from 'react'
import { describe, expect, test } from 'vitest'
import { mount } from '../../../test/mount'
import { ModelsTab } from '../ModelsTab'
import { catalogRows, modelRows, providerRows, pullRows, slotRows } from '../rows'

const GB = 1024 ** 3

const wire = (over: Record<string, unknown> = {}) => ({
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

const q = (sel: string): HTMLElement => {
  const el = document.body.querySelector<HTMLElement>(sel)
  if (!el) throw new Error(`no element matches "${sel}"`)
  return el
}

const button = (label: string): HTMLButtonElement => {
  const scope = document.body.querySelector('.u-modal') ?? document.body
  const found = [...scope.querySelectorAll<HTMLButtonElement>('button')].find((b) => (b.textContent ?? '').trim().startsWith(label))
  if (!found) throw new Error(`no button "${label}"`)
  return found
}

async function clickText(m: ReturnType<typeof mount>, text: string): Promise<void> {
  const el = [...m.container.querySelectorAll<HTMLElement>('button')].find((b) => (b.textContent ?? '').trim().startsWith(text))
  if (!el) throw new Error(`no button "${text}"`)
  await act(async () => {
    el.dispatchEvent(new MouseEvent('click', { bubbles: true, cancelable: true }))
  })
}

async function type(input: HTMLInputElement, value: string): Promise<void> {
  await act(async () => {
    const setter = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value')?.set
    setter?.call(input, value)
    input.dispatchEvent(new Event('input', { bubbles: true }))
    input.dispatchEvent(new Event('change', { bubbles: true }))
  })
}

async function choose(select: HTMLSelectElement, value: string): Promise<void> {
  await act(async () => {
    const setter = Object.getOwnPropertyDescriptor(HTMLSelectElement.prototype, 'value')?.set
    setter?.call(select, value)
    select.dispatchEvent(new Event('change', { bubbles: true }))
  })
}

const models = modelRows([
  { id: 'qwen3-8b-q4', name: 'qwen3-8b-q4', size_bytes: 4 * GB, capabilities: ['chat'], metadata: { context_length: 32768 } },
  { id: 'llama3-8b-q4', name: 'llama3-8b-q4', size_bytes: 5 * GB, capabilities: ['chat'], update_available: true },
  { id: 'a-model-with-a-very-long-name-that-has-to-be-cut', name: 'a-model-with-a-very-long-name-that-has-to-be-cut', size_bytes: 6 * GB, capabilities: ['chat'] },
])

const inUse = modelRows([{ id: 'qwen3-8b-q4', name: 'qwen3-8b-q4', size_bytes: 4 * GB, capabilities: ['chat'] }], slotRows([wire()]))

function tab(over: Partial<Parameters<typeof ModelsTab>[0]> = {}) {
  return mount(
    <ModelsTab
      box={models}
      catalog={[]}
      pulls={[]}
      providers={[]}
      freeBytes={32 * GB}
      pending={null}
      onAction={() => undefined}
      slots={slotRows([wire()])}
      onPut={async () => undefined}
      adding={false}
      onAddingChange={() => undefined}
      onCheckUpdates={() => undefined}
      onAddProvider={async () => undefined}
      {...over}
    />,
  )
}

describe('models tab', () => {
  test('test_box_and_catalog_switch', async () => {
    const catalog = modelRows([{ id: 'qwen3-14b', name: 'qwen3-14b', size_bytes: 9 * GB, capabilities: ['chat'] }])
    const m = tab({ catalog })
    expect(m.text()).toContain('qwen3-8b-q4')
    await m.click('.u-seg-opt:nth-child(2)')
    expect(m.text()).toContain('qwen3-14b')
    m.unmount()
  })

  test('test_pull_progress_and_cancel', () => {
    const pulls = pullRows([{ model_id: 'qwen3-14b', state: 'running', bytes_downloaded: 4 * GB, bytes_total: 8 * GB, hf_repo: 'Qwen/Qwen3-14B-GGUF' }])
    const m = tab({ pulls })
    expect(m.text()).toContain('50%')
    const cancel = m.all('.slots-acts .u-iconbtn').find((b) => b.getAttribute('aria-label') === 'Cancel')
    expect(cancel).toBeTruthy()
    m.unmount()
  })

  test('test_failed_pull_tip_has_reason_and_retry', () => {
    const pulls = pullRows([{ model_id: 'qwen3-14b', state: 'failed', bytes_downloaded: 1, bytes_total: 8, hf_repo: 'Qwen/Qwen3-14B-GGUF', error: 'The download stopped' }])
    const m = tab({ pulls })
    expect(m.q('[role=cell][data-col=state] .u-mark').getAttribute('data-tip')).toContain('The download stopped')
    const retry = m.all('.slots-acts .u-iconbtn').find((b) => b.getAttribute('aria-label') === 'Pull')
    expect(retry).toBeTruthy()
    m.unmount()
  })

  test('test_add_a_model_opens_one_dialog_with_three_ways_in', () => {
    const m = tab({ adding: true })
    expect(q('.u-modal').getAttribute('aria-label')).toBe('Add a model')
    const ways = [...document.body.querySelectorAll('.u-modal .u-seg-opt')].map((o) => o.textContent)
    expect(ways).toEqual(['Folder', 'Hugging Face', 'Model catalog'])
    expect(button('Scan').disabled).toBe(true)
    m.unmount()
  })

  test('test_a_catalog_row_opens_the_dialog_on_the_catalog', async () => {
    const catalog = catalogRows([{ id: 'qwen3-14b', display_name: 'qwen3-14b', size_gb: 9, capabilities: ['chat'], hf_repo: 'Qwen/Qwen3-14B-GGUF' }], [])
    const m = tab({ catalog })
    await m.click('.u-seg-opt:nth-child(2)')
    const pull = m.all('.slots-acts .u-iconbtn').find((b) => b.getAttribute('aria-label') === 'Pull')
    expect(pull).toBeTruthy()
    await act(async () => {
      pull?.dispatchEvent(new MouseEvent('click', { bubbles: true, cancelable: true }))
    })
    expect(q('.u-modal').getAttribute('aria-label')).toBe('Add a model')
    expect(q('.u-modal .u-seg-opt:nth-child(3)').getAttribute('aria-selected')).toBe('true')
    m.unmount()
  })

  test('test_delete_model_in_use_names_slots_and_needs_confirm', async () => {
    const m = tab({ box: inUse })
    const del = m.all('.slots-acts .u-iconbtn').find((b) => b.getAttribute('aria-label') === 'Delete')
    expect(del?.hasAttribute('disabled')).toBe(true)
    expect(del?.getAttribute('data-tip')).toContain('agent')
    await m.click('.slots-acts .u-menu .u-iconbtn')
    const item = [...document.body.querySelectorAll<HTMLElement>('[role=menuitem]')].find((b) => b.textContent === 'Delete')
    expect(item?.hasAttribute('disabled')).toBe(true)
    expect(item?.getAttribute('data-tip')).toContain('agent')
    m.unmount()
  })

  test('test_chips_narrow_the_list_and_the_sort_reorders_it', async () => {
    const box = modelRows([
      { id: 'big', name: 'Big', size_bytes: 20 * GB, capabilities: ['chat'], type: 'llm', created: 100, runs_on: ['gpu-rocm'] },
      { id: 'small', name: 'Small', size_bytes: 2 * GB, capabilities: ['chat'], type: 'llm', created: 200, runs_on: ['cpu'] },
      { id: 'vec', name: 'Vec', size_bytes: GB, capabilities: ['embed'], type: 'embedding', created: 300, runs_on: ['cpu'] },
    ])
    const m = tab({ box })
    const names = () => m.all('.slots-model-name').map((n) => n.textContent)
    expect(names()).toEqual(['Big', 'Small', 'Vec'])
    const chip = (label: string) => m.all('.slots-fchip').find((c) => c.textContent === label) as HTMLElement
    await act(async () => { chip('Embed').click() })
    expect(names()).toEqual(['Vec'])
    expect(chip('Embed').getAttribute('aria-pressed')).toBe('true')
    await act(async () => { chip('Clear filters').click() })
    await act(async () => { chip('CPU').click() })
    expect(names()).toEqual(['Small', 'Vec'])
    await act(async () => { chip('Clear filters').click() })
    const sel = m.q('select[aria-label="Sort by"]') as HTMLSelectElement
    await choose(sel, 'size')
    expect(names()).toEqual(['Vec', 'Small', 'Big'])
    await m.click('[aria-label="Low to high. Click to flip."]')
    expect(names()).toEqual(['Big', 'Small', 'Vec'])
    m.unmount()
  })

  test('test_update_all_counts_only_models_with_updates', () => {
    const m = tab()
    const all = m.all('.slots-tools .u-iconbtn').find((b) => (b.getAttribute('aria-label') ?? '').includes('Update all'))
    expect(all?.getAttribute('aria-label')).toContain('(1)')
    m.unmount()
  })

  test('test_provider_test_result_is_a_mark_with_tip', async () => {
    const providers = providerRows([{ name: 'a-provider', kind: 'remote', description: 'Models somewhere else', models: [{ id: 'm1', name: 'provider model', size_bytes: GB }] }])
    const m = tab({ providers })
    await m.click('.u-seg-opt:nth-child(3)')
    const mark = m.q('.u-list-group .u-mark')
    expect(mark.getAttribute('data-tip')).toBeTruthy()
    const test = m.all('.u-list-group .u-iconbtn').find((b) => b.getAttribute('aria-label') === 'Test connection')
    expect(test).toBeTruthy()
    m.unmount()
  })

  test('test_long_repo_name_ellipsis_with_tip', () => {
    const m = tab()
    const cell = m.all('[role=cell][data-col=model]').find((c) => (c.textContent ?? '').includes('a-model-with-a-very-long-name'))
    expect(cell?.className).toContain('u-list-trunc')
    expect(cell?.getAttribute('data-tip')).toContain('a-model-with-a-very-long-name')
    m.unmount()
  })

  test('test_the_words_hub_and_model_hub_never_appear', () => {
    const m = tab({ catalog: modelRows([{ id: 'qwen3-14b', name: 'qwen3-14b', size_bytes: 9 * GB, capabilities: ['chat'] }]) })
    expect(m.text().toLowerCase()).not.toContain('hub')
    expect(document.body.textContent?.toLowerCase() ?? '').not.toContain('hub')
    m.unmount()
  })
})

describe('put in a slot and providers', () => {
  test('test_put_in_a_slot_calls_swap_with_the_chosen_slot', async () => {
    const put: [string, string][] = []
    const m = tab({ box: inUse, onPut: async (s, id) => void put.push([s, id]) })
    await m.click('[aria-label^="Put"]')
    await act(async () => {
      button('Put').dispatchEvent(new MouseEvent('click', { bubbles: true, cancelable: true }))
    })
    expect(put).toEqual([['agent', 'qwen3-8b-q4']])
    m.unmount()
  })
  test('test_providers_listing_reads_model_strings_and_hides_slot_backed_ones', () => {
    const rows = providerRows([
      { name: 'cloud', url: 'https://x.example', models: ['gpt-a', 'gpt-b'], kind: 'remote' },
      { name: 'agent', kind: 'slot', slot_name: 'agent', models: [] },
      { name: 'hermes', kind: 'remote', managed_by: 'agent:hermes', pinned: true, models: [] },
    ])
    expect(rows.map((r) => r.name)).toEqual(['cloud', 'hermes'])
    expect(rows[0].models.map((x) => x.id)).toEqual(['gpt-a', 'gpt-b'])
    expect(rows[1].pinned).toBe(true)
  })
  test('test_upstream_models_are_not_listed_on_this_box', () => {
    expect(modelRows([{ id: 'hermes-agent', origin: 'upstream' }, { id: 'a', name: 'a' }]).map((r) => r.id)).toEqual(['a'])
  })
})
