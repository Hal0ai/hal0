// @vitest-environment happy-dom
import { act } from 'react'
import { describe, expect, test } from 'vitest'
import { mount } from '../../../test/mount'
import { ProfilesTab } from '../ProfilesTab'
import { profileRows, slotRows } from '../rows'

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

const profiles = profileRows(
  [
    { name: 'agent', seed: true, runtime_family: 'llama-server', runner: 'standard', ctx_size: 32768, flags: '-fa on -np 4', intent: 'Long-context agent' },
    { name: 'mine', seed: false, runtime_family: 'llama-server', runner: 'standard', ctx_size: 8192, flags: '-fa on -np 2', intent: 'Mine' },
  ],
  slotRows([wire(), wire({ name: 'scratch', profile: 'mine', status: 'offline' })]),
)

const q = (sel: string): HTMLElement => {
  const el = document.body.querySelector<HTMLElement>(sel)
  if (!el) throw new Error(`no element matches "${sel}"`)
  return el
}

async function type(input: HTMLInputElement, value: string): Promise<void> {
  await act(async () => {
    const setter = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value')?.set
    setter?.call(input, value)
    input.dispatchEvent(new Event('input', { bubbles: true }))
    input.dispatchEvent(new Event('change', { bubbles: true }))
  })
}

function tab() {
  return mount(<ProfilesTab profiles={profiles} pending={null} onAction={() => undefined} />)
}

const labels = (m: ReturnType<typeof tab>) => m.all('.slots-acts .u-iconbtn').map((b) => b.getAttribute('aria-label'))

describe('profiles tab', () => {
  test('test_built_in_profile_is_editable_but_not_deletable_and_restores_only_when_edited', () => {
    const m = tab()
    const rows = m.all('.u-list-row[data-list=profiles]:not(.u-list-head)')
    const icons = [...rows[0].querySelectorAll<HTMLElement>('.slots-acts .u-iconbtn')].map((b) => b.getAttribute('aria-label'))
    expect(icons).toContain('Edit')
    expect(icons).toContain('Duplicate')
    expect(icons).not.toContain('Delete')
    expect(icons).not.toContain('Restore default')
    m.unmount()
  })

  test('test_edited_built_in_shows_chips_and_restore_shows_the_difference', async () => {
    const edited = profileRows(
      [{ name: 'code', seed: true, runtime_family: 'llama-server', runner: 'standard', ctx_size: 65536, flags: '-np 2', intent: 'Coding', edited: true, default_updated: true, default: { ctx_size: 32768, flags: '-np 2' } }],
      [],
    )
    const m = mount(<ProfilesTab profiles={edited} pending={null} onAction={() => {}} />)
    expect(m.q('.u-list-row[data-list=profiles]:not(.u-list-head)').textContent).toContain('edited')
    const restore = m.q('[aria-label="Restore default"]')
    await act(async () => {
      restore.dispatchEvent(new MouseEvent('click', { bubbles: true, cancelable: true }))
    })
    const dialog = document.body.querySelector('.u-modal')?.textContent ?? ''
    expect(dialog).toContain('66k')
    expect(dialog).toContain('33k')
    m.unmount()
  })

  test('test_clone_name_rule_and_duplicate_refused', async () => {
    const m = tab()
    const duplicate = m.all('.u-list-row[data-list=profiles]:not(.u-list-head)')[0].querySelector<HTMLElement>('[aria-label=Duplicate]')
    await act(async () => {
      duplicate?.dispatchEvent(new MouseEvent('click', { bubbles: true, cancelable: true }))
    })
    const save = [...document.body.querySelectorAll<HTMLButtonElement>('button')].find((b) => (b.textContent ?? '').trim() === 'Save')
    expect(save).toBeTruthy()
    // A disabled Save says why in visible text, not only a tooltip.
    await type(q('.u-modal input') as HTMLInputElement, 'Bad Name')
    expect(save?.disabled).toBe(true)
    expect(document.body.querySelector('.u-modal .slots-why')?.textContent).toContain('lowercase')
    await type(q('.u-modal input') as HTMLInputElement, 'agent')
    expect(save?.disabled).toBe(true)
    expect(document.body.textContent).toContain('That name is taken.')
    expect(document.body.querySelector('.u-modal .slots-why')?.textContent).toContain('taken')
    await type(q('.u-modal input') as HTMLInputElement, 'mine-copy')
    expect(save?.disabled).toBe(false)
    m.unmount()
  })

  test('test_a_flag_the_server_refuses_is_named_in_the_form_and_blocks_save', async () => {
    const m = tab()
    const duplicate = m.all('.u-list-row[data-list=profiles]:not(.u-list-head)')[0].querySelector<HTMLElement>('[aria-label=Duplicate]')
    await act(async () => {
      duplicate?.dispatchEvent(new MouseEvent('click', { bubbles: true, cancelable: true }))
    })
    const save = [...document.body.querySelectorAll<HTMLButtonElement>('button')].find((b) => (b.textContent ?? '').trim() === 'Save')
    expect(save?.disabled).toBe(false)
    const flags = q('.u-modal input[aria-label=Flags]') as HTMLInputElement
    await type(flags, '-fa on -ngl 99')
    expect(save?.disabled).toBe(true)
    expect(document.body.textContent).toContain('-ngl is hardware')
    expect(document.body.querySelector('.u-modal .slots-why')?.textContent).toContain('flags')
    await type(flags, '-fa on')
    expect(save?.disabled).toBe(false)
    m.unmount()
  })

  test('test_delete_profile_in_use_is_refused_and_names_slots', () => {
    const m = tab()
    const yours = m.all('.u-list-row[data-list=profiles]:not(.u-list-head)')[1]
    const del = yours.querySelector<HTMLElement>('[aria-label=Delete]')
    expect(del?.hasAttribute('disabled')).toBe(true)
    expect(del?.getAttribute('data-tip')).toContain('scratch')
    m.unmount()
  })

  test('test_backend_column_uses_engine_dot_device', () => {
    const m = tab()
    const cell = m.all('[role=cell][data-col=backend]')[0]
    expect(cell.textContent).toBe('llama.cpp · ROCm')
    m.unmount()
  })

  test('test_confirming_delete_sends_the_delete_once_and_closes_the_dialog', async () => {
    const spare = profileRows([{ name: 'spare', seed: false, runtime_family: 'llama-server', runner: 'standard', ctx_size: 4096, flags: '', intent: 'Spare' }], [])
    const seen: { kind: string; confirmed?: boolean; name?: string }[] = []
    const m = mount(<ProfilesTab profiles={spare} pending={null} onAction={(a) => seen.push({ kind: a.kind, confirmed: a.confirmed, name: a.profile?.name })} />)
    await act(async () => {
      m.q('.slots-acts [aria-label=Delete]').dispatchEvent(new MouseEvent('click', { bubbles: true, cancelable: true }))
    })
    expect(seen).toEqual([])
    const confirm = [...document.body.querySelectorAll<HTMLButtonElement>('.u-modal button')].find((b) => b.textContent === 'Delete')
    expect(confirm).toBeTruthy()
    await act(async () => {
      confirm?.dispatchEvent(new MouseEvent('click', { bubbles: true, cancelable: true }))
    })
    expect(seen).toEqual([{ kind: 'delete', confirmed: true, name: 'spare' }])
    expect(document.body.querySelector('.u-modal')).toBeNull()
    m.unmount()
  })
})
