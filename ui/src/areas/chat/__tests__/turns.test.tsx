// @vitest-environment happy-dom
import { describe, expect, test, vi } from 'vitest'
import type { MemoryItem, RichState } from '../../../api/v2/types'
import type { Turn } from '../../../api/v2/chat'
import { mount } from '../../../test/mount'
import { PlainTurn } from '../PlainTurn'
import { RichTurn } from '../RichTurn'
import { EMPTY_RICH } from '../stream'
import { Thread, type ThreadItem } from '../Thread'

const turn: Turn = { id: 'turn-1', role: 'agent', text: 'The reply.', agent: 'hal0', slot: 'agent', model: 'qwen3.8-27b-q4_k_m' }

const memory = (id: string, bank: string): MemoryItem => ({
  id,
  text: 'The site deploys from the main branch.',
  bank,
  tags: ['project:website'],
  kind: 'fact',
  agent: 'hal0',
  install: null,
  run: 'run-4f2a',
  promoted_from: null,
  created_at: '2026-12-08T09:00:00Z',
})

const rich = (over: Partial<RichState> = {}): RichState => ({ ...EMPTY_RICH, ...over })

describe('rich turn', () => {
  test('test_route_line_names_agent_and_slot', () => {
    const m = mount(<RichTurn turn={turn} text="The reply." rich={rich()} live={false} />)
    const text = m.text()
    expect(text).toContain('hal0')
    expect(text).toContain('agent')
    m.unmount()
  })

  test('test_steps_render_while_running_and_settle', () => {
    const running = rich({ steps: [{ tool_id: 't1', name: 'hal0-memory.save', summary: 'plan for run-4f2a', state: 'running', duration_ms: null }] })
    const m = mount(<RichTurn turn={turn} text="The reply." rich={running} live={false} />)
    expect(m.text()).toContain('hal0-memory.save')
    expect(m.all('.u-mark-live')).toHaveLength(1)
    m.unmount()

    const done = rich({ steps: [{ tool_id: 't1', name: 'hal0-memory.save', summary: 'plan for run-4f2a', state: 'ok', duration_ms: 600 }] })
    const m2 = mount(<RichTurn turn={turn} text="The reply." rich={done} live={false} />)
    expect(m2.all('.u-mark-ok')).toHaveLength(1)
    expect(m2.all('.u-mark-live')).toHaveLength(0)
    m2.unmount()
  })

  test('test_recalled_and_saved_chips_expand_to_rows_with_bank', async () => {
    const state = rich({ recalled: [memory('mem-1', 'shared')], saved: [memory('mem-2', 'private-hal0')] })
    const m = mount(<RichTurn turn={turn} text="The reply." rich={state} live={false} />)
    expect(m.text()).toContain('Recalled 1')
    expect(m.text()).toContain('Saved 1')
    await m.click('.chat-chip-btn')
    expect(m.text()).toContain('shared bank')
    expect(m.text()).toContain('The site deploys from the main branch.')
    m.unmount()
  })

  test('test_no_chip_shows_raw_kind_text', async () => {
    const tagged = { ...memory('mem-1', 'shared'), tags: ['project:website', 'topic:slots', 'plan:pricing', 'agent:hal0', 'slot:agent'] }
    const state = rich({ recalled: [tagged] })
    const m = mount(<RichTurn turn={turn} text="The reply." rich={state} live={false} projectNames={{ website: 'Website' }} />)
    await m.click('.chat-chip-btn')
    const text = m.text()
    expect(text).not.toMatch(/[a-z]+:[a-z]+/)
    expect(text).toContain('Website')
    expect(text).toContain('slots')
    expect(text).toContain('pricing')
    expect(text).toContain('hal0')
    expect(m.all('.u-chip-accent')).toHaveLength(1)
    const tips = m.all('.u-chip').map((c) => c.getAttribute('data-tip') ?? '')
    expect(tips.some((t) => t.includes('project:website'))).toBe(true)
    m.unmount()
  })

  test('test_blocked_save_chip_links_to_agent_grants', async () => {
    const onOpenGrants = vi.fn()
    const state = rich({ saveBlocked: 'the shared bank is read only' })
    const m = mount(<RichTurn turn={turn} text="The reply." rich={state} live={false} onOpenGrants={onOpenGrants} />)
    await m.click('.chat-chip-btn')
    expect(onOpenGrants).toHaveBeenCalledWith('hal0')
    m.unmount()
  })

  test('test_generated_image_has_alt_text', () => {    const state = rich({ images: [{ url: 'https://box.example/banner.png', alt: 'A dark sky with an amber halo' }] })
    const m = mount(<RichTurn turn={turn} text="The reply." rich={state} live={false} />)
    const img = m.q('.chat-image img') as HTMLImageElement
    expect(img.getAttribute('alt')).toBe('A dark sky with an amber halo')
    m.unmount()
  })
})

describe('plain turn', () => {
  test('test_plain_turn_shows_one_warn_mark_and_no_markdown', () => {
    const m = mount(<PlainTurn turn={turn} text="The whole reply." pendingApprovals={0} onOpenRuns={() => {}} />)
    expect(m.all('.u-mark-warn')).toHaveLength(1)
    expect(m.all('.u-mark')).toHaveLength(1)
    expect(m.all('.chat-prose')).toHaveLength(0)
    expect(m.q('.chat-plain').textContent).toBe('The whole reply.')
    m.unmount()
  })

  test('test_plain_turn_links_pending_approvals_to_runs', async () => {
    const onOpenRuns = vi.fn()
    const m = mount(<PlainTurn turn={turn} text="The whole reply." pendingApprovals={2} onOpenRuns={onOpenRuns} />)
    await m.click('.chat-plain-link')
    expect(onOpenRuns).toHaveBeenCalled()
    m.unmount()
  })
})

describe('thread', () => {
  test('test_render_throw_shows_plain_turn_with_all_text', () => {
    const broken = {
      id: 'turn-2',
      role: 'agent',
      text: 'Every word of the reply stays readable.',
      agent: 'hal0',
      slot: 'agent',
      model: 'qwen3.8-27b-q4_k_m',
    } as Turn
    // The step of the rich view breaks while it renders.
    const state = rich({
      steps: [
        {
          tool_id: 't1',
          get name(): string {
            throw new Error('the renderer broke')
          },
          summary: 'plan for run-4f2a',
          state: 'running',
          duration_ms: null,
        } as RichState['steps'][number],
      ],
    })
    const item: ThreadItem = { turn: broken, text: broken.text, rich: state, mode: 'rich', live: false, pendingApprovals: 0 }
    const m = mount(
      <div>
        <Thread items={[item]} onOpenGrants={() => {}} onOpenRuns={() => {}} />
        <span id="composer">still here</span>
      </div>,
    )
    expect(m.q('.chat-plain').textContent).toBe('Every word of the reply stays readable.')
    expect(m.q('#composer').textContent).toBe('still here')
    m.unmount()
  })
})
