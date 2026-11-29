// One way for a dashboard test to wait for react-query (#3953, #4114).
//
// react-query hands results to React through a zero-delay timer, so a test that has set requests
// in motion has to wait real time, and how much depends on the machine. A fixed wait (one 4 ms
// tick, three zero-delay ticks) was enough on an idle machine and not on a loaded CI runner,
// where the answer arrived late and the test read "nothing arrived". Delaying the mocked answers
// by 30 ms showed it: 86 tests across four files failed that way.
//
// So: tick until two ticks in a row find no query fetching and no mutation running, which lets
// the last answer reach React and any request it starts get going. Bounded: hitting the bound is
// a failure that names what never finished, so a request that hangs neither passes as "nothing
// arrived" nor hangs the suite.
//
// A quiet cache is not a drawn screen (#4194): the result reaches React a render
// later, and a component that copies it into its own state in an effect draws
// it one render after that. A test that then reads the DOM waits for what it
// reads, with waitForDom below, not for quiet ticks.
//
// Test-only. Imported by test files; nothing in the app imports it.
import { act } from 'react'
import type { QueryClient } from '@tanstack/react-query'

/** Ticks before settleQueries gives up. Each is one zero-delay timer turn inside act(). */
export const SETTLE_TICKS = 250
/** Consecutive ticks with nothing in flight that count as settled. */
export const QUIET_TICKS = 2

const tick = () =>
  act(async () => {
    await new Promise((resolve) => setTimeout(resolve, 0))
  })

/** What is still in flight, for the error message: query keys and a mutation count. */
export function unfinished(qc: QueryClient): string {
  const queries = qc
    .getQueryCache()
    .findAll({ fetchStatus: 'fetching' })
    .map((query) => JSON.stringify(query.queryKey))
  const mutations = qc.isMutating()
  return [...queries, ...(mutations ? [`${mutations} mutation(s)`] : [])].join(', ')
}

export interface SettleOptions {
  /**
   * Also wait for mutations (the default). A test that holds a mutation open on purpose, to act
   * while it is in flight, passes `false` and waits for the queries only.
   */
  mutations?: boolean
}

/** Wait until nothing is in flight on `qc` for QUIET_TICKS ticks in a row; throw at the bound. */
export async function settleQueries(qc: QueryClient, opts: SettleOptions = {}): Promise<void> {
  const mutations = opts.mutations !== false
  let quiet = 0
  for (let i = 0; i < SETTLE_TICKS; i++) {
    await tick()
    if (qc.isFetching() === 0 && (!mutations || qc.isMutating() === 0)) {
      quiet += 1
      if (quiet >= QUIET_TICKS) return
    } else {
      quiet = 0
    }
  }
  throw new Error(`settleQueries(): still waiting after ${SETTLE_TICKS} ticks for ${unfinished(qc)}`)
}

/**
 * Tick inside act() until `check()` is true; throw naming `what` at the bound (#4194).
 *
 * For a test that asserts on the DOM: it waits for the thing it then reads,
 * however many renders that takes, and a result that never comes fails with
 * what was missing instead of an `undefined` further down.
 */
export async function waitForDom(check: () => boolean, what: string): Promise<void> {
  for (let i = 0; i < SETTLE_TICKS; i++) {
    if (check()) return
    await tick()
  }
  if (check()) return
  throw new Error(`waitForDom(): still waiting after ${SETTLE_TICKS} ticks for ${what}`)
}
