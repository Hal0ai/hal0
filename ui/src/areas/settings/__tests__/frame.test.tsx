// @vitest-environment happy-dom
import { act } from 'react'
import { afterEach, beforeEach, describe, expect, test, vi } from 'vitest'
import { mount } from '../../../test/mount'
import { SettingsView } from '../SettingsView'
import { SECTIONS, SETTINGS_INDEX, searchSettings } from '../index-entries'
import { usePendingStore, useSetting, type ApplyClass } from '../pending'

const settle = () => act(async () => { await new Promise((r) => setTimeout(r, 20)) })

const route = { area: 'settings' as const, tab: 'access', params: {} }

beforeEach(() => {
  usePendingStore.setState({ pending: [] })
  window.location.hash = ''
  // The frame's section reads the box; the tests here are about the frame itself.
  vi.stubGlobal('fetch', vi.fn(async () => new Response('[]', { status: 200, headers: { 'Content-Type': 'application/json' } })))
})

afterEach(() => vi.unstubAllGlobals())

interface ProbeProps {
  id: string
  service?: string
  applyClass: ApplyClass
  apply: (v: string) => Promise<void>
}

/** One setting control, wired the way the sections wire theirs. */
function Probe({ id, service, applyClass, apply }: ProbeProps) {
  const setting = useSetting({ key: id, section: 'Network', label: id, saved: 'old', applyClass, service }, apply)
  return (
    <button id={id} type="button" onClick={() => void setting.set('new')}>
      {setting.value}
    </button>
  )
}

describe('settings frame', () => {
  test('test_nine_sections_in_order', () => {
    expect(SECTIONS.map((s) => s.id)).toEqual([
      'access', 'network', 'updates', 'storage', 'hardware', 'secrets', 'health', 'backup', 'about',
    ])
    const m = mount(<SettingsView route={route} />)
    const shown = m.all('.se-list .se-sec b').map((b) => b.textContent)
    expect(shown).toEqual(['Access', 'Network', 'Updates', 'Storage', 'Hardware', 'Secrets', 'Health', 'Backup and reset', 'About'])
    m.unmount()
  })

  test('test_search_finds_by_label_and_words_and_jumps', async () => {
    expect(searchSettings('sign-in').map((e) => e.id)).toContain('signin')
    expect(searchSettings('mdns').map((e) => e.id)).toContain('local_name')
    expect(searchSettings('')).toEqual([])
    const m = mount(<SettingsView route={route} />)
    await m.type('.se-search input', 'mdns')
    await settle()
    const hits = m.all('.se-hit')
    expect(hits.length).toBe(1)
    await m.click('.se-hit')
    await settle()
    expect(window.location.hash).toBe('#settings/network')
    m.unmount()
  })

  test('test_search_no_match_message', async () => {
    const m = mount(<SettingsView route={route} />)
    await m.type('.se-search input', 'nothing here')
    await settle()
    expect(m.text()).toContain('No setting matches')
    m.unmount()
  })

  test('test_now_class_change_applies_at_once_without_the_bar', async () => {
    const applied: string[] = []
    const m = mount(
      <>
        <SettingsView route={route} />
        <Probe id="now-key" applyClass="now" apply={async (v) => { applied.push(v) }} />
      </>,
    )
    await m.click('#now-key')
    await settle()
    expect(applied).toEqual(['new'])
    expect(m.all('.se-bar').length).toBe(0)
    m.unmount()
  })

  test('test_restart_class_changes_collect_in_one_bar', async () => {
    const m = mount(
      <>
        <SettingsView route={route} />
        <Probe id="svc-key" service="hal0-api" applyClass="service" apply={async () => {}} />
      </>,
    )
    await m.click('#svc-key')
    await settle()
    expect(m.all('.se-bar').length).toBe(1)
    expect(m.text()).toContain('1 change needs hal0-api to restart')
    m.unmount()
  })

  test('test_bar_names_the_services_that_restart_once_each', async () => {
    const m = mount(
      <>
        <SettingsView route={route} />
        <Probe id="a-key" service="hal0-api" applyClass="service" apply={async () => {}} />
        <Probe id="b-key" service="hal0-api" applyClass="service" apply={async () => {}} />
        <Probe id="c-key" service="slots" applyClass="service" apply={async () => {}} />
      </>,
    )
    await m.click('#a-key')
    await m.click('#b-key')
    await m.click('#c-key')
    await settle()
    const bar = m.q('.se-bar').textContent ?? ''
    expect(bar).toContain('3 changes need')
    expect(bar).toContain('hal0-api')
    expect(bar).toContain('slots')
    expect(bar.match(/hal0-api/g)?.length).toBe(1)
    m.unmount()
  })

  test('test_discard_restores_every_control', async () => {
    const m = mount(
      <>
        <SettingsView route={route} />
        <Probe id="d-key" service="slots" applyClass="service" apply={async () => {}} />
      </>,
    )
    await m.click('#d-key')
    await settle()
    expect(m.q('#d-key').textContent).toBe('new')
    await m.click('.se-bar button')
    await settle()
    expect(m.q('#d-key').textContent).toBe('old')
    expect(m.all('.se-bar').length).toBe(0)
    m.unmount()
  })

  test('test_apply_failure_keeps_pending_and_reports', async () => {
    const m = mount(
      <>
        <SettingsView route={route} />
        <Probe id="f-key" service="slots" applyClass="service" apply={async () => { throw new Error('the box said no') }} />
      </>,
    )
    await m.click('#f-key')
    await settle()
    const buttons = m.all('.se-bar button')
    await m.click('.se-bar .u-btn-primary')
    await settle()
    expect(m.text()).toContain('the box said no')
    expect(m.all('.se-bar').length).toBe(1)
    expect(buttons.length).toBe(2)
    m.unmount()
  })

  test('test_leaving_the_area_with_pending_changes_keeps_them', async () => {
    const first = mount(
      <>
        <SettingsView route={route} />
        <Probe id="keep-key" service="slots" applyClass="service" apply={async () => {}} />
      </>,
    )
    await first.click('#keep-key')
    await settle()
    first.unmount()
    expect(usePendingStore.getState().all().map((p) => p.key)).toEqual(['keep-key'])
    const second = mount(<SettingsView route={route} />)
    await settle()
    expect(second.all('.se-bar').length).toBe(1)
    second.unmount()
  })
})

describe('settings index', () => {
  test('test_every_section_has_an_entry', () => {
    for (const s of SECTIONS) {
      expect(SETTINGS_INDEX.some((e) => e.section === s.id)).toBe(true)
    }
  })
})
