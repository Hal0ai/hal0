// @vitest-environment happy-dom
import { afterEach, describe, expect, test } from 'vitest'
import { waitForDom } from '../../../test/settle-queries'
import { mount } from '../../../test/mount'
import { PluginStrip } from '../PluginStrip'
import { stubEventSource, stubFetch } from './helpers'

const agent = (name: string) => ({ name, kind: 'hermes-profile', created_at: '2026-12-08T09:00:00Z', grants: { slots: [], shared: 'none', tools: [], may_run: [] } })
const ALL_OK = { provider: 'ok', memory: 'ok', map: 'ok', runs: 'ok', events: 'ok' }

const restore: (() => void)[] = []
afterEach(() => {
  while (restore.length) restore.pop()?.()
})

describe('plugin strip', () => {
  test('test_an_agent_whose_health_route_404s_is_never_green', async () => {
    // hal0 reported; hermes answers 404 (it has not reported yet).
    restore.push(stubFetch({ '/api/identity/agents': { agents: [agent('hal0'), agent('hermes')] }, '/api/agents/hal0/plugin-health': { agent: 'hal0', pieces: ALL_OK } }))
    restore.push(stubEventSource().restore)
    const m = mount(<PluginStrip />)
    await waitForDom(() => m.text().includes('Not reported yet'), 'the unknown line')
    expect(m.text()).not.toContain('All five pieces answer')
    expect(m.text()).toContain('hermes')
    m.unmount()
  })

  test('test_every_agent_reporting_ok_is_green', async () => {
    restore.push(stubFetch({ '/api/identity/agents': { agents: [agent('hal0')] }, '/api/agents/hal0/plugin-health': { agent: 'hal0', pieces: ALL_OK } }))
    restore.push(stubEventSource().restore)
    const m = mount(<PluginStrip />)
    await waitForDom(() => m.text().includes('All five pieces answer'), 'the ok line')
    m.unmount()
  })

  test('test_no_report_at_all_is_unknown', async () => {
    restore.push(stubFetch({ '/api/identity/agents': { agents: [agent('hermes')] } }))
    restore.push(stubEventSource().restore)
    const m = mount(<PluginStrip />)
    await waitForDom(() => m.text().includes('No agent has reported yet'), 'the none line')
    expect(m.text()).not.toContain('All five pieces answer')
    m.unmount()
  })
})
