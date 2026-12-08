// @vitest-environment happy-dom
import { useState } from 'react'
import { useQuery } from '@tanstack/react-query'
import { describe, expect, test } from 'vitest'
import { mount } from './mount'

function Counter() {
  const [n, setN] = useState(0)
  return <button id="b" onClick={() => setN(n + 1)}>{`n=${n}`}</button>
}
function Typer() {
  const [v, setV] = useState('')
  return (
    <div>
      <input id="i" value={v} onChange={(e) => setV(e.target.value)} />
      <span id="o">{v}</span>
    </div>
  )
}
function Seeded() {
  const { data } = useQuery<string>({ queryKey: ['k'], queryFn: () => Promise.reject(new Error('no')) })
  return <i>{data}</i>
}

describe('mount', () => {
  test('test_mount_renders_and_unmounts', () => {
    const m = mount(<p>hello</p>)
    expect(m.text()).toBe('hello')
    m.unmount()
    expect(document.body.textContent).toBe('')
  })
  test('test_click_runs_handler_inside_act', async () => {
    const m = mount(<Counter />)
    await m.click('#b')
    expect(m.text()).toBe('n=1')
    m.unmount()
  })
  test('test_type_fires_change', async () => {
    const m = mount(<Typer />)
    await m.type('#i', 'abc')
    expect(m.q('#o').textContent).toBe('abc')
    m.unmount()
  })
  test('test_query_data_is_seeded', () => {
    const m = mount(<Seeded />, { queryData: [[['k'], 'seeded']] })
    expect(m.text()).toBe('seeded')
    m.unmount()
  })
  test('test_q_throws_naming_the_selector_when_missing', () => {
    const m = mount(<p>x</p>)
    expect(() => m.q('.nope')).toThrow('.nope')
    m.unmount()
  })
})
