// @vitest-environment happy-dom
import { act, useState } from 'react'
import { describe, expect, test, vi } from 'vitest'
import type { Agent, SlotLike } from '../../../api/v2/types'
import { mount, type Mounted } from '../../../test/mount'
import { Composer } from '../Composer'

const agent = (name: string, slots: string[], def: string): Agent => ({
  name,
  kind: 'hermes-profile',
  created_at: '2026-12-08T09:00:00Z',
  grants: {
    slots,
    default_slot: def,
    shared: 'read',
    private_read: true,
    private_write: true,
    tools: ['hal0-memory'],
    may_run: [],
  },
})

const slot = (name: string, type: string, labels?: string[]): SlotLike =>
  ({
    name,
    type,
    labels,
    device: 'gpu-rocm',
    model: 'qwen3.8-27b-q4_k_m',
    state: 'loaded',
    metrics: {},
  }) as unknown as SlotLike

const SLOTS = [slot('agent', 'llm'), slot('code', 'llm', ['chat', 'vision']), slot('embed', 'embedding'), slot('stt', 'transcription')]

const noop = async () => {}

const PROJECT = {
  slug: 'p',
  name: 'P',
  path: '/mnt/p',
  default_agent: 'hal0',
  instructions: '',
  merge_mode: 'manual',
  judge_slot: null,
  protected_paths: [],
  test_command: null,
  network_lockdown: false,
} as never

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
    const m = mount(
      <Composer
        agent={agent('hal0', ['agent', 'code'], 'agent')}
        agents={[agent('hal0', ['agent', 'code'], 'agent')]}
        slots={SLOTS}
        project={null}
        running={false}
        onSend={noop}
        onSteer={noop}
        onStop={noop}
        onSwitchAgent={() => {}}
      />,
    )
    await m.click('.chat-pick-slot')
    const items = m.all('.chat-slot-opt b').map((i) => i.textContent)
    expect(items).toEqual(['agent', 'code'])
    m.unmount()
  })

  test('test_utility_slots_never_listed', async () => {
    const m = mount(
      <Composer
        agent={agent('hal0', ['agent', 'embed', 'stt'], 'agent')}
        agents={[agent('hal0', ['agent', 'embed', 'stt'], 'agent')]}
        slots={SLOTS}
        project={null}
        running={false}
        onSend={noop}
        onSteer={noop}
        onStop={noop}
        onSwitchAgent={() => {}}
      />,
    )
    await m.click('.chat-pick-slot')
    // One granted model slot: nothing to choose, the popover shows it.
    expect(m.all('.chat-slot-opt')).toHaveLength(0)
    expect(m.q('.chat-pop-slot').textContent).toContain('qwen3.8-27b-q4_k_m')
    expect(m.q('.chat-pop-slot').textContent).not.toContain('embed')
    m.unmount()
  })

  test('test_send_disabled_when_empty_and_while_sending', async () => {
    const onSend = vi.fn(() => new Promise<void>(() => {}))
    const m = mount(
      <Composer
        agent={agent('hal0', ['agent'], 'agent')}
        agents={[agent('hal0', ['agent'], 'agent')]}
        slots={SLOTS}
        project={null}
        running={false}
        onSend={onSend}
        onSteer={noop}
        onStop={noop}
        onSwitchAgent={() => {}}
      />,
    )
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
    const m = mount(
      <Composer
        agent={agent('hal0', ['agent'], 'agent')}
        agents={[agent('hal0', ['agent'], 'agent')]}
        slots={SLOTS}
        project={null}
        running={false}
        onSend={onSend}
        onSteer={noop}
        onStop={noop}
        onSwitchAgent={() => {}}
      />,
    )
    await m.type('.chat-input', 'hello')
    await press(m, 'Enter', true)
    expect(onSend).not.toHaveBeenCalled()
    await press(m, 'Enter')
    expect(onSend).toHaveBeenCalledTimes(1)
    m.unmount()
  })

  test('test_running_shows_stop_and_steer', () => {
    const m = mount(
      <Composer
        agent={agent('hal0', ['agent'], 'agent')}
        agents={[agent('hal0', ['agent'], 'agent')]}
        slots={SLOTS}
        project={null}
        running
        onSend={noop}
        onSteer={noop}
        onStop={noop}
        onSwitchAgent={() => {}}
      />,
    )
    expect(m.all('button[aria-label="Stop"]').length).toBe(1)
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
        running={false}
        project={PROJECT}
        files={[
          { path: 'package.json', size: 2048 },
          { path: 'README.md', size: 100 },
        ]}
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

  test('test_mention_list_shows_sizes_and_sends_the_file', async () => {
    const hal0 = agent('hal0', ['agent'], 'agent')
    const onSend = vi.fn(async () => {})
    const m = mount(
      <Composer
        agent={hal0}
        agents={[hal0]}
        slots={SLOTS}
        project={PROJECT}
        running={false}
        files={[{ path: 'package.json', size: 2048 }]}
        onSend={onSend}
        onSteer={noop}
        onStop={noop}
        onSwitchAgent={() => {}}
      />,
    )
    await m.type('.chat-input', 'look at @')
    expect(m.q('.chat-mention-size').textContent).toBe('2.0 KB')
    await m.click('.chat-mention')
    await m.click('.chat-send')
    expect(onSend).toHaveBeenCalledWith({
      text: 'look at @package.json',
      slot: 'agent',
      files: ['package.json'],
    })
    m.unmount()
  })

  test('test_attach_popover_lists_folder_files_and_chip_removes', async () => {
    const hal0 = agent('hal0', ['agent'], 'agent')
    const onSend = vi.fn(async () => {})
    const m = mount(
      <Composer
        agent={hal0}
        agents={[hal0]}
        slots={SLOTS}
        project={PROJECT}
        running={false}
        files={[{ path: 'src/a.ts', size: 10 }]}
        onSend={onSend}
        onSteer={noop}
        onStop={noop}
        onSwitchAgent={() => {}}
      />,
    )
    await m.click('button[aria-label="Attach"]')
    expect(m.q('.chat-pop-attach').textContent).toContain('type @')
    await m.click('.chat-pop-attach .chat-pop-opt')
    expect(m.q('.chat-att-name').textContent).toBe('src/a.ts')
    await m.type('.chat-input', 'x')
    await m.click('.chat-send')
    expect(onSend).toHaveBeenCalledWith({
      text: 'x',
      slot: 'agent',
      files: ['src/a.ts'],
    })
    m.unmount()
  })

  test('test_attach_is_off_without_a_project', () => {
    const hal0 = agent('hal0', ['agent'], 'agent')
    const m = mount(
      <Composer
        agent={hal0}
        agents={[hal0]}
        slots={SLOTS}
        project={null}
        running={false}
        onSend={noop}
        onSteer={noop}
        onStop={noop}
        onSwitchAgent={() => {}}
      />,
    )
    expect((m.q('button[aria-label="Attach"]') as HTMLButtonElement).disabled).toBe(true)
    m.unmount()
  })

  test('test_slot_choice_is_sent_and_unload_only_with_a_route', async () => {
    const hal0 = agent('hal0', ['agent', 'code'], 'agent')
    const onSend = vi.fn(async () => {})
    const onUnload = vi.fn(async () => {})
    const m = mount(
      <Composer
        agent={hal0}
        agents={[hal0]}
        slots={SLOTS}
        project={null}
        running={false}
        onSend={onSend}
        onSteer={noop}
        onStop={noop}
        onSwitchAgent={() => {}}
        onUnloadSlot={onUnload}
      />,
    )
    await m.click('.chat-pick-slot')
    await act(async () => {
      m.all('.chat-slot-opt')[1].dispatchEvent(new MouseEvent('click', { bubbles: true }))
    })
    expect(m.q('.chat-pick-slot').textContent).toBe('slot code')
    await m.type('.chat-input', 'hi')
    await m.click('.chat-send')
    expect(onSend).toHaveBeenCalledWith({
      text: 'hi',
      slot: 'code',
      files: [],
    })
    await m.click('.chat-pick-slot')
    await m.click('.chat-slot-unload')
    expect(onUnload).toHaveBeenCalledWith('code')
    m.unmount()
  })

  test('test_slot_popover_is_read_only_without_unload', async () => {
    const hal0 = agent('hal0', ['agent'], 'agent')
    const m = mount(
      <Composer
        agent={hal0}
        agents={[hal0]}
        slots={SLOTS}
        project={null}
        running={false}
        onSend={noop}
        onSteer={noop}
        onStop={noop}
        onSwitchAgent={() => {}}
      />,
    )
    await m.click('.chat-pick-slot')
    expect(m.all('.chat-slot-unload')).toHaveLength(0)
    m.unmount()
  })
})
