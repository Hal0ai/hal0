// @vitest-environment happy-dom
import { act } from 'react'
import { describe, expect, test, vi } from 'vitest'
import { mount } from '../../../test/mount'
import { SlotModals } from '../SlotModals'
import { SlotsTab } from '../SlotsTab'
import { modelRows, slotRows } from '../rows'

const GB = 1024 ** 3

let verdict = 'fits'
vi.mock('../../../api/client', async (orig) => ({
  ...(await orig<typeof import('../../../api/client')>()),
  apiPost: vi.fn(async () => ({ results: [{ model_id: 'chat-model', verdict, needed_mb: 3072, gtt_free_mb: 8192, gtt_total_mb: 65536 }] })),
}))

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

/** The overlays live in a portal, so the queries look at the document. */
const q = (sel: string): HTMLElement => {
  const el = document.body.querySelector<HTMLElement>(sel)
  if (!el) throw new Error(`no element matches "${sel}"`)
  return el
}

const all = (sel: string): HTMLElement[] => [...document.body.querySelectorAll<HTMLElement>(sel)]

const button = (label: string): HTMLButtonElement => {
  const found = all('button').find((b) => (b.textContent ?? '').trim() === label)
  if (!found) throw new Error(`no button "${label}"`)
  return found as HTMLButtonElement
}

async function pickModel(name: string): Promise<void> {
  const row = [...document.querySelectorAll<HTMLElement>('[role=radiogroup][aria-label=Model] [role=radio]')].find((r) => r.querySelector('b')?.textContent === name)
  if (!row) throw new Error(`no model ${name}`)
  await act(async () => {
    row.click()
  })
}

async function choose(select: HTMLSelectElement, value: string): Promise<void> {
  await act(async () => {
    const setter = Object.getOwnPropertyDescriptor(HTMLSelectElement.prototype, 'value')?.set
    setter?.call(select, value)
    select.dispatchEvent(new Event('change', { bubbles: true }))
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

const models = modelRows([
  { id: 'chat-model', name: 'chat-model', size_bytes: 2 * GB, capabilities: ['chat'] },
  { id: 'embed-model', name: 'embed-model', size_bytes: GB, capabilities: ['embed'] },
  { id: 'big-model', name: 'big-model', size_bytes: 64 * GB, capabilities: ['chat'] },
])

describe('slot actions', () => {
  test('test_swap_shows_fit_before_start', async () => {
    const row = slotRows([wire()])[0]
    const m = mount(
      <SlotModals
        modal={{ kind: 'swap', row }}
        models={models}
        profiles={[]}
        slots={[row]}
        freeBytes={8 * GB}
        onClose={() => undefined}
        onConfirm={async () => undefined}
      />,
    )
    await pickModel('chat-model')
    expect(document.body.textContent).toContain('It fits.')
    expect(button('Swap').disabled).toBe(false)
    m.unmount()
  })

  test('test_swap_says_the_verdict_in_words_for_each_answer', async () => {
    const cases: [string, string][] = [
      ['fits', '✓ model + ceiling ≈ 3 GB · 8 GB GTT free — fits'],
      ['tight', '◐ ≈ 3 GB needed · 8 GB GTT free — tight. May load with swap pressure; lower the ceiling or free another slot.'],
      ['exceeds', '○ ≈ 3 GB needed · exceeds 8 GB free — will likely fail to load. Saves anyway; the slot will report the failure.'],
      ['exceeds_total', '○ ≈ 3 GB needed · exceeds 64 GB total GTT — will likely fail to load. Saves anyway; the slot will report the failure.'],
    ]
    for (const [v, text] of cases) {
      verdict = v
      const row = slotRows([wire()])[0]
      const m = mount(<SlotModals modal={{ kind: 'swap', row }} models={models} profiles={[]} slots={[row]} freeBytes={8 * GB} onClose={() => undefined} onConfirm={async () => undefined} />)
      await pickModel('chat-model')
      await act(async () => { await Promise.resolve() })
      expect(q('[data-testid=fit-hint]').textContent).toBe(text)
      m.unmount()
    }
    verdict = 'unknown'
    const row = slotRows([wire()])[0]
    const m = mount(<SlotModals modal={{ kind: 'swap', row }} models={models} profiles={[]} slots={[row]} freeBytes={8 * GB} onClose={() => undefined} onConfirm={async () => undefined} />)
    await pickModel('chat-model')
    await act(async () => { await Promise.resolve() })
    expect(document.body.querySelector('[data-testid=fit-hint]')).toBeNull()
    m.unmount()
    verdict = 'fits'
  })

  test('test_swap_rows_carry_the_sentence_in_their_mark', async () => {
    const row = slotRows([wire()])[0]
    const m = mount(<SlotModals modal={{ kind: 'swap', row }} models={models} profiles={[]} slots={[row]} freeBytes={8 * GB} onClose={() => undefined} onConfirm={async () => undefined} />)
    const mark = (name: string) => [...document.querySelectorAll<HTMLElement>('[role=radio]')].find((r) => r.querySelector('b')?.textContent === name)?.querySelector('[data-tip]')?.getAttribute('data-tip')
    expect(mark('chat-model')).toBe('✓ model + ceiling ≈ 2 GB · 8 GB GTT free — fits')
    expect(mark('big-model')).toContain('exceeds 8 GB free')
    m.unmount()
  })

  test('test_swap_that_does_not_fit_disables_start_and_says_how_much_short', async () => {
    const row = slotRows([wire()])[0]
    const m = mount(
      <SlotModals
        modal={{ kind: 'swap', row }}
        models={models}
        profiles={[]}
        slots={[row]}
        freeBytes={GB}
        onClose={() => undefined}
        onConfirm={async () => undefined}
      />,
    )
    await pickModel('big-model')
    expect(document.body.textContent).toContain('Short by')
    expect(button('Swap').disabled).toBe(true)
    m.unmount()
  })

  test('test_create_name_rule_and_duplicate_refused', async () => {
    const rows = slotRows([wire()])
    const m = mount(
      <SlotModals
        modal={{ kind: 'create' }}
        models={models}
        profiles={[]}
        slots={rows}
        freeBytes={8 * GB}
        onClose={() => undefined}
        onConfirm={async () => undefined}
      />,
    )
    expect(button('Create').disabled).toBe(true)
    // A disabled primary button says why in visible text, not only a tooltip.
    expect(document.body.querySelector('.slots-why')?.textContent).toBe('Give it a name to continue.')
    await type(q('input') as HTMLInputElement, 'Bad Name')
    expect(button('Create').disabled).toBe(true)
    expect(document.body.querySelector('.slots-why')?.textContent).toContain('lowercase')
    await type(q('input') as HTMLInputElement, 'agent')
    expect(button('Create').disabled).toBe(true)
    expect(document.body.textContent).toContain('That name is taken.')
    expect(document.body.querySelector('.slots-why')?.textContent).toContain('taken')
    await type(q('input') as HTMLInputElement, 'worker')
    expect(button('Create').disabled).toBe(false)
    expect(document.body.querySelector('.slots-why')).toBeNull()
    m.unmount()
  })

  test('test_create_utility_slot_offers_only_matching_models', async () => {
    const rows = slotRows([wire()])
    const m = mount(
      <SlotModals
        modal={{ kind: 'create' }}
        models={models}
        profiles={[]}
        slots={rows}
        freeBytes={8 * GB}
        onClose={() => undefined}
        onConfirm={async () => undefined}
      />,
    )
    const options = () => [...document.querySelectorAll('[role=radiogroup][aria-label=Model] [role=radio] b')].map((o) => o.textContent)
    expect(options()).toEqual(['chat-model', 'big-model'])
    await act(async () => {
      ;(document.querySelector('[aria-label=Kind] button:nth-child(5)') as HTMLElement).click()
    })
    expect(options()).toEqual(['embed-model'])
    m.unmount()
  })

  test('test_rename_warns_callers_keep_working_by_address', () => {
    const row = slotRows([wire()])[0]
    const m = mount(
      <SlotModals
        modal={{ kind: 'rename', row }}
        models={models}
        profiles={[]}
        slots={[row]}
        freeBytes={8 * GB}
        onClose={() => undefined}
        onConfirm={async () => undefined}
      />,
    )
    expect(document.body.textContent).toContain('Callers keep working')
    m.unmount()
  })

  test('test_delete_with_callers_needs_typed_name', async () => {
    const row = slotRows([wire()], [
      { name: 'hal0', kind: 'hermes-profile', created_at: '', grants: { slots: ['agent'], default_slot: 'agent', shared: 'read', private_read: true, private_write: false, tools: [], may_run: [] } },
    ])[0]
    const m = mount(
      <SlotModals
        modal={{ kind: 'delete', row }}
        models={models}
        profiles={[]}
        slots={[row]}
        freeBytes={8 * GB}
        onClose={() => undefined}
        onConfirm={async () => undefined}
      />,
    )
    expect(button('Delete').disabled).toBe(true)
    await type(q('input') as HTMLInputElement, 'agent')
    expect(button('Delete').disabled).toBe(false)
    m.unmount()
  })

  test('test_delete_failure_keeps_row', async () => {
    const row = slotRows([wire()])[0]
    const m = mount(
      <SlotModals
        modal={{ kind: 'delete', row }}
        models={models}
        profiles={[]}
        slots={[row]}
        freeBytes={8 * GB}
        onClose={() => undefined}
        onConfirm={async () => {
          throw new Error('The slot was not deleted.')
        }}
      />,
    )
    await act(async () => {
      button('Delete').click()
      await new Promise((r) => setTimeout(r, 0))
    })
    expect(document.body.textContent).toContain('The slot was not deleted.')
    expect(q('.u-modal')).toBeTruthy()
    m.unmount()
  })

  test('test_actions_disabled_while_one_is_pending_on_that_slot', () => {
    const rows = slotRows([wire()])
    const m = mount(<SlotsTab rows={rows} pending="agent" onAction={() => undefined} onOpen={() => undefined} onCreate={() => undefined} memory={null} onOpenMemory={() => undefined} />)
    const icons = m.all('[data-col=actions] .u-iconbtn')
    expect(icons.length).toBeGreaterThan(0)
    for (const b of icons) expect(b.hasAttribute('disabled')).toBe(true)
    m.unmount()
  })
})

describe('making room', () => {
  test('test_swap_that_does_not_fit_offers_to_unload_other_slots', async () => {
    const rows = slotRows([wire(), wire({ name: 'code', memory_mb: 4096 })])
    const m = mount(<SlotModals modal={{ kind: 'swap', row: rows[0] }} models={models} profiles={[]} slots={rows} freeBytes={1 * GB} onClose={() => undefined} onConfirm={async () => undefined} />)
    await pickModel('big-model')
    expect(document.body.textContent).toContain('Unload to make room')
    expect(document.querySelectorAll('.slots-room-row input')).toHaveLength(1)
    m.unmount()
  })
})
