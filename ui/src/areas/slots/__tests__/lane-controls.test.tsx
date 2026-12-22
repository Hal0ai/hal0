// @vitest-environment happy-dom
import { afterEach, expect, test } from 'vitest'
import { parseHash } from '../../../app/route'
import { mount } from '../../../test/mount'
import { LaneControls } from '../LaneControls'
import { COPY } from '../copy'

afterEach(() => {
  window.location.hash = ''
})

test('test_the_logs_button_opens_that_slots_log', async () => {
  const none = () => {}
  const m = mount(<LaneControls slot={{ name: 'npu-chat', status: 'ready' }} onStart={none} onStop={none} onRestart={none} onEdit={none} />)
  await m.click(`button[aria-label="${COPY.action.logs}"]`)
  expect(parseHash(window.location.hash)).toMatchObject({ area: 'activity', tab: 'logs', params: { source: 'slot:npu-chat' } })
  m.unmount()
})
