// @vitest-environment happy-dom
import { act, useState } from 'react'
import { describe, expect, test, vi } from 'vitest'
import type { Agent, SlotLike } from '../../../api/v2/types'
import { mount, type Mounted } from '../../../test/mount'
import { Composer } from '../Composer'
import { TEXT } from '../copy'

const agent = (name: string, slots: string[], def: string): Agent => ({
  name,
  kind: 'hermes-profile',
  created_at: '2026-12-08T09:00:00Z',
  grants: { slots, default_slot: def, shared: 'read', private_read: true, private_write: true, tools: ['hal0-memory'], may_run: [] },
})

const slot = (name: string, type: string, labels?: string[]): SlotLike =>
  ({ name, type, labels, device: 'gpu-rocm', model: 'qwen3.8-27b-q4_k_m', state: 'loaded', metrics: {} }) as unknown as SlotLike

const SLOTS = [slot('agent', 'llm'), slot('code', 'llm', ['chat', 'vision']), slot('embed', 'embedding'), slot('stt', 'transcription')]

const noop = async () => {}

async function attachFile(m: Mounted, file: File): Promise<void> {
  const input = m.q('.chat-file-input') as HTMLInputElement
  Object.defineProperty(input, 'files', { value: [file], configurable: true })
  await act(async () => {
    input.dispatchEvent(new Event('change', { bubbles: true }))
  })
}

async function press(m: Mounted, key: string, shiftKey = false): Promise<void> {
  const ta = m.q('.chat-input')
  await act(async () => {
    ta.dispatchEvent(new KeyboardEvent('keydown', { key, shiftKey, bubbles: true }))
  })
}

/** The composer with a real agent switch: the parent holds the agent that is in use. */
function Harness({ agents }: { agents: Agent[] }) {
  const [name, setName] = useState(agents[0].name)
  const current = agents.find((a) => a.name === name) ?? agents[0]
  return (
    <Composer
      agent={current}
      agents={agents}
      slots={SLOTS}
      project={null}
      running={false}
      onSend={noop}
      onSteer={noop}
      onStop={noop}
      onSwitchAgent={setName}
    />
  )
}

describe('composer', () => {
  test('test_slot_picker_lists_only_granted_model_slots', async () => {
    const m = mount(<Composer agent={agent('hal0', ['agent', 'code'], 'agent')} agents={[agent('hal0', ['agent', 'code'], 'agent')]} slots={SLOTS} project={null} running={false} onSend={noop} onSteer={noop} onStop={noop} onSwitchAgent={() => {}} />)
    await m.click('.chat-pick-slot')
    const items = m.all('.u-menu-item').map((i) => i.textContent)
    expect(items).toEqual(['agent', 'code'])
    m.unmount()
  })

  test('test_utility_slots_never_listed', async () => {
    const m = mount(<Composer agent={agent('hal0', ['agent', 'embed', 'stt'], 'agent')} agents={[agent('hal0', ['agent', 'embed', 'stt'], 'agent')]} slots={SLOTS} project={null} running={false} onSend={noop} onSteer={noop} onStop={noop} onSwitchAgent={() => {}} />)
    await m.click('.chat-pick-slot')
    const items = m.all('.u-menu-item').map((i) => i.textContent)
    expect(items).toEqual(['agent'])
    m.unmount()
  })

  test('test_image_refused_when_slot_model_cannot_see', async () => {
    const m = mount(<Composer agent={agent('hal0', ['agent'], 'agent')} agents={[agent('hal0', ['agent'], 'agent')]} slots={SLOTS} project={null} running={false} onSend={noop} onSteer={noop} onStop={noop} onSwitchAgent={() => {}} />)
    await attachFile(m, new File(['x'], 'shot.png', { type: 'image/png' }))
    expect(m.q('.chat-refusal').textContent).toBe(TEXT.imageRefused)
    m.unmount()
  })

  test('test_non_image_file_is_refused', async () => {
    const m = mount(<Composer agent={agent('hal0', ['code'], 'code')} agents={[agent('hal0', ['code'], 'code')]} slots={SLOTS} project={null} running={false} onSend={noop} onSteer={noop} onStop={noop} onSwitchAgent={() => {}} />)
    await attachFile(m, new File(['x'], 'notes.txt', { type: 'text/plain' }))
    expect(m.q('.chat-refusal').textContent).toBe(TEXT.fileRefused)
    m.unmount()
  })

  test('test_send_disabled_when_empty_and_while_sending', async () => {
    const onSend = vi.fn(() => new Promise<void>(() => {}))
    const m = mount(<Composer agent={agent('hal0', ['agent'], 'agent')} agents={[agent('hal0', ['agent'], 'agent')]} slots={SLOTS} project={null} running={false} onSend={onSend} onSteer={noop} onStop={noop} onSwitchAgent={() => {}} />)
    const send = () => m.q('.chat-send') as HTMLButtonElement
    expect(send().disabled).toBe(true)
    await m.type('.chat-input', 'hello')
    expect(send().disabled).toBe(false)
    await m.click('.chat-send')
    expect(send().disabled).toBe(true)
    expect(onSend).toHaveBeenCalledTimes(1)
    m.unmount()
  })

  test('test_enter_sends_shift_enter_adds_line', async () => {
    const onSend = vi.fn(async (msg: { text: string }) => {
      expect(msg.text).toBe('hello')
    })
    const m = mount(<Composer agent={agent('hal0', ['agent'], 'agent')} agents={[agent('hal0', ['agent'], 'agent')]} slots={SLOTS} project={null} running={false} onSend={onSend} onSteer={noop} onStop={noop} onSwitchAgent={() => {}} />)
    await m.type('.chat-input', 'hello')
    await press(m, 'Enter', true)
    expect(onSend).not.toHaveBeenCalled()
    await press(m, 'Enter')
    expect(onSend).toHaveBeenCalledTimes(1)
    m.unmount()
  })

  test('test_running_shows_stop_and_steer', () => {
    const m = mount(<Composer agent={agent('hal0', ['agent'], 'agent')} agents={[agent('hal0', ['agent'], 'agent')]} slots={SLOTS} project={null} running onSend={noop} onSteer={noop} onStop={noop} onSwitchAgent={() => {}} />)
    expect(m.text()).toContain('Stop')
    expect(m.q('.chat-send').getAttribute('aria-label')).toBe('Steer')
    m.unmount()
  })

  test('test_switch_agent_resets_slot_to_its_default', async () => {
    const hal0 = agent('hal0', ['agent', 'code'], 'agent')
    const builder = agent('builder', ['code'], 'code')
    const m = mount(<Harness agents={[hal0, builder]} />)
    expect(m.q('.chat-pick-slot').textContent).toBe('slot agent')
    await m.click('.chat-pick-agent')
    const items = m.all('.u-menu-item')
    await act(async () => {
      items[1].dispatchEvent(new MouseEvent('click', { bubbles: true }))
    })
    expect(m.q('.chat-pick-slot').textContent).toBe('slot code')
    m.unmount()
  })

  test('test_draft_survives_agent_switch', async () => {
    const hal0 = agent('hal0', ['agent'], 'agent')
    const builder = agent('builder', ['code'], 'code')
    const m = mount(<Harness agents={[hal0, builder]} />)
    await m.type('.chat-input', 'half a thought')
    await m.click('.chat-pick-agent')
    const items = m.all('.u-menu-item')
    await act(async () => {
      items[1].dispatchEvent(new MouseEvent('click', { bubbles: true }))
    })
    expect((m.q('.chat-input') as HTMLTextAreaElement).value).toBe('half a thought')
    m.unmount()
  })

  test('test_mention_inserts_selected_file', async () => {
    const hal0 = agent('hal0', ['agent'], 'agent')
    const m = mount(
      <Composer
        agent={hal0}
        agents={[hal0]}
        slots={SLOTS}
        project={null}
        running={false}
        files={['package.json', 'README.md']}
        onSend={noop}
        onSteer={noop}
        onStop={noop}
        onSwitchAgent={() => {}}
      />,
    )
    await m.type('.chat-input', '@')
    expect(m.all('.chat-mention')).toHaveLength(2)
    await m.click('.chat-mention')
    expect((m.q('.chat-input') as HTMLTextAreaElement).value).toContain('@package.json')
    m.unmount()
  })
})
