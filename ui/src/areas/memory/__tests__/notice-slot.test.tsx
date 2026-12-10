// @vitest-environment happy-dom
import { describe, expect, test, vi } from 'vitest'
import { mount } from '../../../test/mount'
import { NoticeSlot } from '../NoticeSlot'
import { buildNotices, type PageNotice } from '../notices'

const note = (id: string, tone: PageNotice['tone']): PageNotice => ({ id, tone, title: `Title ${id}` })

describe('the page notice slot', () => {
  test('renders nothing when there is no notice', () => {
    const view = mount(<NoticeSlot notices={[]} />)
    expect(view.container.querySelector('[data-testid="mm-notices"]')).toBeNull()
  })

  test('lists notices, worst first, each with its action', async () => {
    const onClick = vi.fn()
    const list = buildNotices({ extra: [note('a', 'info'), { ...note('b', 'err'), action: { label: 'Fix it', onClick } }, note('c', 'warn')] })
    expect(list.map((n) => n.id)).toEqual(['b', 'c', 'a'])
    const view = mount(<NoticeSlot notices={list} />)
    expect(view.container.querySelectorAll('.u-banner')).toHaveLength(3)
    await view.click('button')
    expect(onClick).toHaveBeenCalledOnce()
  })
})
